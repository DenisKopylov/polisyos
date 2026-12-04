from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.runtime.http.dependencies import parse_artifact_ids


def test_parse_artifact_ids_validates_native_values() -> None:
    values = ["sha256:" + "a" * 64, "sha256:" + "b" * 64]

    assert parse_artifact_ids(values) == [ArtifactID(value) for value in values]


def test_parse_artifact_ids_rejects_invalid_value() -> None:
    with pytest.raises(ValidationError):
        parse_artifact_ids(["sha256:" + "a" * 64, "not-an-artifact-id"])


def test_history_acquisition_reader_keeps_get_and_refuses_http_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI, Request

    from polisyos.core.artifacts.signing import KeyPair
    from polisyos.runtime.http import container, deployment_security
    from polisyos.runtime.http.dependencies import get_acquisition_action_service
    from polisyos.runtime.http.errors import RuntimeHTTPError
    from tests._helpers.runtime_http import deployment_security_config_mapping

    pair = KeyPair.generate()
    public_key = tmp_path / "original-producer.pub"
    public_key.write_bytes(pair.public_pem())
    raw = deployment_security_config_mapping(tmp_path)
    raw["acquisition_authority"] = {
        "history_decision_verifier": {
            "signer_identity": "test://acquisition-issuer",
            "public_key_path": str(public_key),
            "verification_key_id": pair.key_id,
            "verifier_provenance_ref": "synthetic-test-only",
        }
    }
    app = FastAPI()
    app.state.runtime_deployment_security = deployment_security.build_deployment_security(
        deployment_security.DeploymentSecurityConfig.from_mapping(raw)
    )
    service = object()
    resolutions: list[str] = []

    def resolve_service(request: Request) -> object:
        resolutions.append(request.method)
        return service

    monkeypatch.setattr(container, "resolve_acquisition_action_service", resolve_service)

    def receive(method: str) -> Request:
        return Request({"type": "http", "method": method, "app": app})

    with pytest.raises(RuntimeHTTPError) as refused:
        get_acquisition_action_service(receive("POST"))
    assert (refused.value.status_code, refused.value.code) == (
        403,
        "acquisition_history_reader_read_only",
    )
    assert resolutions == []
    assert get_acquisition_action_service(receive("GET")) is service
    assert resolutions == ["GET"]
