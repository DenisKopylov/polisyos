"""The render route must receive its document scope explicitly."""

from __future__ import annotations

from typing import Any

import pytest

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.contracts.runtime import BureaucraticRenderRequest
from polisyos.runtime.http.services.bureaucratic_rendering import BureaucraticRenderingService


def test_render_requires_explicit_scope_and_preserves_ukrainian_template(
    runtime_api_env: dict[str, Any],
) -> None:
    packet_id = runtime_api_env["decision_packet_artifact_id"]
    client = runtime_api_env["client"]

    base_body = {
        "genre": "postanova_kmu",
        "jurisdiction": "ua",
        "language": "uk",
    }
    route = f"/api/v1/artifacts/{packet_id}/render"

    for missing in ("jurisdiction", "language"):
        body = dict(base_body)
        body.pop(missing)
        response = client.post(route, json=body)

        assert response.status_code == 400, response.text
        assert response.json()["code"] == "bureaucratic_render_scope_required"
        assert "document" not in response.json()

    unsupported_response = client.post(
        route,
        json={**base_body, "jurisdiction": "de", "language": "en"},
    )
    assert unsupported_response.status_code == 400, unsupported_response.text
    assert unsupported_response.json()["code"] == "bureaucratic_render_jurisdiction_unsupported"
    assert "document" not in unsupported_response.json()

    response = client.post(route, json=base_body)

    assert response.status_code == 200, response.text
    document = response.json()["document"]
    assert document["jurisdiction"] == "ua"
    assert document["language"] == "uk"
    assert document["template"]["id"] == "ua.kmu.postanova.v1"
    assert document["template"]["jurisdiction"] == "ua"


def test_render_service_does_not_treat_the_dto_default_as_a_selection() -> None:
    service = BureaucraticRenderingService(store=object())
    with pytest.raises(ValueError, match="bureaucratic_render_scope_required"):
        service.render_document(
            ArtifactID("sha256:" + "0" * 64),
            BureaucraticRenderRequest(genre="postanova_kmu"),
        )
