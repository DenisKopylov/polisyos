"""Red-first HTTP boundary test for the DS17 confidence-ledger risk-spend route."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

pytest.importorskip("fastapi")

from _helpers.runtime_http import iter_framework_routes

from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.authorization import (
    ResourceBindingSource,
    get_route_action_permission_dependency,
)
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.routes.governed_projections import (
    _get_confidence_ledger_risk_spend_projection_service,
)
from polisyos.runtime.http.services.confidence_ledger_risk_spend_contracts import (
    AvailableConfidenceLedgerRiskSpendPacket,
    ConfidenceLedgerRiskSpendPacketCandidate,
)
from polisyos.runtime.http.services.confidence_ledger_risk_spend_projection import (
    ConfidenceLedgerRiskSpendProjectionService,
)
from polisyos.runtime.http.services.governed_projections import (
    GovernedProjectionService,
    GuardedProjectionId,
)
from tests.unit.runtime.http.test_confidence_ledger_risk_spend_projection import (
    _copy_source,
    coherent_over_spend_artifact,
    historic_n11_owner_artifact,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _build_secure_client,
    _claims,
    _fixture_bearer,
)

_PATH = "/api/v1/exports/governed-projections/confidence-ledger-risk-spend"
_DYNAMIC_PATH = "/api/v1/exports/governed-projections/{projection_id}"
_SOURCE = "architecture/policy_design_case/layer3_gy_confidence_ledger_contract.json"


def _secure_client(runtime_api_env, *, role: PolicyOSRole, suffix: str):
    """Create one tenant-bound caller for the protected-operation assertion."""
    bearer = _fixture_bearer(suffix)
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    provider.put_claim(
        bearer,
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti=f"jwt-{suffix}",
            roles=frozenset({role}),
        ),
    )
    return client, {
        "Authorization": f"Bearer {bearer}",
        "X-Tenant-ID": runtime_api_env["tenant_a"],
    }


@pytest.mark.parametrize("historical", [False, True], ids=["registered", "historic"])
def test_confidence_ledger_risk_spend_operation_is_typed_and_protected(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    historical: bool,
) -> None:
    """Require the static reviewer operation; C00 observes its dynamic-route 422 red."""
    analyst, analyst_headers = _secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="ds17-analyst",
    )
    viewer, viewer_headers = _secure_client(
        runtime_api_env,
        role=PolicyOSRole.VIEWER,
        suffix="ds17-viewer",
    )
    source = Path(__file__).resolve().parents[4] / _SOURCE
    if historical:
        source = _copy_source(tmp_path, historical=True)
        service = ConfidenceLedgerRiskSpendProjectionService(tmp_path)
        for client in (analyst, viewer):
            monkeypatch.setitem(
                client.app.dependency_overrides,
                _get_confidence_ledger_risk_spend_projection_service,
                lambda: service,
            )
    response = analyst.get(_PATH, headers=analyst_headers)

    assert response.status_code == 200, (
        "DS17 C02 missing: the typed review-protected confidence-ledger risk-spend "
        f"operation is absent at {_PATH}; received HTTP {response.status_code}: {response.text}"
    )

    routes = tuple(iter_framework_routes(analyst.app))
    static_index, static_route = next(
        (index, route)
        for index, route in enumerate(routes)
        if route.path == _PATH and "GET" in route.methods
    )
    dynamic_index, _ = next(
        (index, route)
        for index, route in enumerate(routes)
        if route.path == _DYNAMIC_PATH and "GET" in route.methods
    )
    dependency = get_route_action_permission_dependency(static_route)
    assert static_index < dynamic_index
    assert dependency.requirement.permission is RuntimePermission.RUNS_REVIEW
    assert dependency.requirement.resource_binding.source is ResourceBindingSource.TENANT_COLLECTION

    payload = response.json()
    adapter = TypeAdapter(static_route.response_model)
    typed_payload = adapter.validate_json(response.content, strict=True)
    assert not isinstance(typed_payload, dict)
    assert typed_payload.model_dump(mode="json") == payload
    with pytest.raises(ValidationError):
        adapter.validate_json(
            json.dumps({**payload, "unexpected": "DS17 typed-contract probe"}),
            strict=True,
        )
    assert payload["projection_id"] == "confidence-ledger-risk-spend"
    assert payload["intended_audience"] == "REVIEWER"
    assert payload["intended_audiences"] == ["REVIEWER", "EXPERT", "MACHINE"]
    assert "PUBLIC" not in payload["intended_audiences"]
    assert payload["availability"] == "available"
    expected = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    assert payload["source"]["artifact_content_hash"] == expected
    assert payload["replay_pins"]["artifact_content_hash"] == expected

    replay = analyst.get(payload["replay_address"], headers=analyst_headers)
    assert replay.status_code == 200
    assert replay.json()["projection_hash"] == payload["projection_hash"]
    stale = analyst.get(
        _PATH,
        headers=analyst_headers,
        params={"projection_hash": "sha256:" + "0" * 64},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "governed_projection_replay_pin_mismatch"
    assert stale.json()["extensions"]["field"] == "projection_hash"

    denied = viewer.get(_PATH, headers=viewer_headers)
    assert denied.status_code == 403
    assert denied.json()["code"] == "action_permission_denied"


def test_confidence_ledger_risk_spend_openapi_is_strict_measured_negative(
    runtime_api_env,
) -> None:
    schema = runtime_api_env["app"].openapi()
    operation = schema["paths"][_PATH]["get"]
    response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    example = operation["responses"]["200"]["content"]["application/json"]["examples"]["default"][
        "value"
    ]
    parsed = TypeAdapter(ConfidenceLedgerRiskSpendPacketCandidate).validate_json(
        json.dumps(example),
        strict=True,
    )

    assert operation["operationId"] == "get_confidence_ledger_risk_spend_projection"
    assert response_schema["discriminator"]["propertyName"] == "availability"
    assert set(response_schema["discriminator"]["mapping"]) == {
        "available",
        "source_blocked",
        "artifact_missing",
        "invalid_source",
    }
    assert isinstance(parsed, AvailableConfidenceLedgerRiskSpendPacket)
    assert len(parsed.payload.refusal_instance_refs) == 1
    assert len(parsed.payload.acquisition_instance_refs) == 2
    assert len(parsed.payload.obligation_class_risk_spend) == 15
    assert len(parsed.payload.instrument_definitions) == 13
    assert parsed.payload.positive_register.population_count == 0
    assert parsed.payload.total_spend.amount.fraction == 0
    assert parsed.payload.coverage_assessment.value == "open_world_unresolved"
    assert parsed.payload.status == "not_promoted"


def test_nested_outside_owner_issue_fails_closed_through_worker_service_and_api(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / _SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        json.dumps(coherent_over_spend_artifact(0), sort_keys=True),
        encoding="utf-8",
    )
    hook_root = tmp_path / "worker-hook"
    hook_root.mkdir()
    (hook_root / "sitecustomize.py").write_text(
        "\n".join(
            (
                "from tools.quality.validation import check_layer3_gy_confidence_ledger as owner",
                "original = owner.validate_payload",
                "def validate_payload(payload):",
                "    result = original(payload)",
                "    issues = list(result.get('issues') or [])",
                "    if issues:",
                "        first = dict(issues[0])",
                "        first['detail'] = {'code': 'outside_diagnostic'}",
                "        result = {**result, 'issues': [first, *issues[1:]]}",
                "    return result",
                "owner.validate_payload = validate_payload",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(hook_root))
    source_service = GovernedProjectionService(tmp_path)
    resolution = source_service.resolve_guarded_source(
        GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND
    )
    assert resolution.validation is not None
    assert "outside_diagnostic" in resolution.validation.issue_codes
    service = ConfidenceLedgerRiskSpendProjectionService(tmp_path)
    analyst, headers = _secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="ds17-nested-owner-issue",
    )
    analyst.app.dependency_overrides[_get_confidence_ledger_risk_spend_projection_service] = (
        lambda: service
    )
    try:
        response = analyst.get(_PATH, headers=headers)
    finally:
        analyst.app.dependency_overrides.pop(
            _get_confidence_ledger_risk_spend_projection_service,
            None,
        )

    assert response.status_code == 200, response.text
    assert response.json()["availability"] == "invalid_source"


@pytest.mark.parametrize("edition", ["historic", "registered"])
def test_confidence_ledger_risk_spend_http_consumes_owner_document(
    runtime_api_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edition: str,
) -> None:
    """Exercise exact over-spend and source-swap behavior through the protected route."""
    from dataclasses import replace

    from tools.quality.validation import check_layer3_gy_confidence_ledger as n11_owner

    baseline = (
        historic_n11_owner_artifact()
        if edition == "historic"
        else json.loads((Path(__file__).resolve().parents[4] / _SOURCE).read_bytes())
    )
    source_path = tmp_path / _SOURCE
    source_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_bytes = (json.dumps(baseline, indent=2, sort_keys=True) + "\n").encode()
    source_path.write_bytes(baseline_bytes)

    service = ConfidenceLedgerRiskSpendProjectionService(tmp_path)
    analyst, headers = _secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix=f"ds17-{edition}-document",
    )
    analyst.app.dependency_overrides[_get_confidence_ledger_risk_spend_projection_service] = (
        lambda: service
    )
    try:
        available = analyst.get(_PATH, headers=headers)
        assert available.status_code == 200, available.text
        assert available.json()["availability"] == "available"
        assert available.json()["freshness"]["state"] == "observed"

        actual = GovernedProjectionService.resolve_guarded_source

        def resolve_without_receipt(service_owner, projection_id, *args, **kwargs):
            resolution = actual(service_owner, projection_id, *args, **kwargs)
            if service_owner._repository_root != tmp_path:
                return resolution
            assert resolution.source is not None and resolution.validation is not None
            assert resolution.validation.worker_validation_receipt_hash is not None
            validation = resolution.validation.model_copy(
                update={"worker_validation_receipt_hash": None}
            )
            source = resolution.source.model_copy(update={"validation": validation})
            return replace(resolution, validation=validation, source=source)

        def check_missing_receipt() -> None:
            with monkeypatch.context() as removal:
                removal.setattr(
                    GovernedProjectionService, "resolve_guarded_source", resolve_without_receipt
                )
                missing = analyst.get(_PATH, headers=headers)
            assert missing.status_code == 200, missing.text
            packet = missing.json()
            assert packet["availability"] == "invalid_source"
            assert packet["freshness"]["state"] == "invalid_source"
            assert packet["source_blocked_reason"] is None
            assert packet.get("worker_validation_receipt_hash") is None
            assert "payload" not in packet and "total_spend" not in packet

        check_missing_receipt()
        cases = (
            coherent_over_spend_artifact(0, source_artifact=baseline),
            coherent_over_spend_artifact(1, source_artifact=baseline),
            coherent_over_spend_artifact(2, source_artifact=baseline),
            coherent_over_spend_artifact(
                2,
                stale_total=True,
                source_artifact=baseline,
            ),
        )
        for case in cases:
            case_bytes = (json.dumps(case, indent=2, sort_keys=True) + "\n").encode()
            source_path.write_bytes(case_bytes)
            response = analyst.get(_PATH, headers=headers)
            assert response.status_code == 200, response.text
            packet = response.json()
            assert packet["availability"] == "source_blocked"
            assert packet["source_blocked_reason"] == "over_spend"
            assert packet["freshness"]["state"] == "observed"
            assert packet["freshness"]["source_as_of"] == packet["as_of"]
            assert packet["source_artifact_content_hash"] == (
                "sha256:" + hashlib.sha256(case_bytes).hexdigest()
            )
            assert "payload" not in packet
            assert "total_spend" not in packet
            assert "spend_numerator" not in packet

        replay = analyst.get(packet["replay_address"], headers=headers)
        assert replay.status_code == 200
        assert replay.json()["projection_hash"] == packet["projection_hash"]
        assert replay.json()["availability"] == "source_blocked"
        assert "payload" not in replay.json()

        check_missing_receipt()
        rebound = coherent_over_spend_artifact(
            2,
            stale_total=True,
            source_artifact=baseline,
        )
        epoch = rebound["n12_epoch_reference_projection"]
        epoch["scope_anchor_ref"] = rebound["conformance_ledger_projection"]["scope_anchor_ref"]
        epoch["projection_hash"] = n11_owner._ledger_content_hash(
            {key: value for key, value in epoch.items() if key != "projection_hash"}
        )
        for edge in rebound["projection_edges"]:
            if edge["consumer_scope"] == "n12_epoch_reference":
                edge["consumer_projection_hash"] = epoch["projection_hash"]
        n11_owner._set_confidence_contract_identities(rebound)  # noqa: SLF001
        rebound_bytes = (json.dumps(rebound, indent=2, sort_keys=True) + "\n").encode()
        source_path.write_bytes(rebound_bytes)
        rejected_scope = analyst.get(_PATH, headers=headers)
        assert rejected_scope.status_code == 200, rejected_scope.text
        rejected_packet = rejected_scope.json()
        assert rejected_packet["availability"] == "invalid_source"
        assert rejected_packet["freshness"]["state"] == "invalid_source"
        assert rejected_packet["source_blocked_reason"] is None
        assert "payload" not in rejected_packet
        assert "total_spend" not in rejected_packet

        source_path.write_bytes(baseline_bytes)

        def resolve_then_switch(service_owner, projection_id, *args, **kwargs):
            resolution = actual(service_owner, projection_id, *args, **kwargs)
            if service_owner._repository_root == tmp_path:
                assert resolution.validation is not None
                assert resolution.validation.source_payload_equal is True
                source_path.write_bytes(rebound_bytes)
            return resolution

        monkeypatch.setattr(
            GovernedProjectionService,
            "resolve_guarded_source",
            resolve_then_switch,
        )
        switched = analyst.get(_PATH, headers=headers)
        assert switched.status_code == 200, switched.text
        switched_packet = switched.json()
        assert switched_packet["availability"] == "invalid_source"
        assert switched_packet["freshness"]["state"] == "invalid_source"
        assert switched_packet["source_blocked_reason"] is None
        assert "payload" not in switched_packet
        assert "total_spend" not in switched_packet
    finally:
        analyst.app.dependency_overrides.pop(
            _get_confidence_ledger_risk_spend_projection_service,
            None,
        )
