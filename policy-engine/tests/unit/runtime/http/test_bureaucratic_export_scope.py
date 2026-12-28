"""Legacy bureaucratic export must not invent an unselected jurisdiction."""

from __future__ import annotations

from typing import Any


def test_export_requires_scope_and_keeps_explicit_ukrainian_template(
    runtime_api_env: dict[str, Any],
) -> None:
    client = runtime_api_env["client"]
    packet = runtime_api_env["quality_artifact_id"]
    path = f"/api/v1/artifacts/{packet}/export"
    selected = {"genre": "postanova_kmu", "jurisdiction": "ua", "language": "uk"}

    for missing in (None, *selected):
        params = {} if missing is None else {k: v for k, v in selected.items() if k != missing}
        response = client.get(path, params=params)
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "bureaucratic_export_scope_required"
        assert {"content", "filename"}.isdisjoint(response.json())

    for jurisdiction in ("unknown", "de"):
        response = client.get(path, params={**selected, "jurisdiction": jurisdiction})
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "bureaucratic_export_jurisdiction_unsupported"
        assert {"content", "filename"}.isdisjoint(response.json())

    ukrainian = client.get(
        path,
        params={**selected, "valid_at": "2022-02-24T00:00:00Z"},
    )
    assert ukrainian.status_code == 200, ukrainian.text
    document = ukrainian.json()
    assert document["metadata"]["template_id"] == "ua.kmu.postanova.v1"
    assert document["filename"].startswith("postanova_kmu-")
    assert "Кабінету Міністрів України" in document["content"]
    assert "Draft" in document["metadata"]["watermark"]
    assert ukrainian.headers["x-policyos-export-as-of"] == "2022-02-24T00:00:00+00:00"

    blocked = runtime_api_env["decision_packet_artifact_id"]
    refused = client.get(f"/api/v1/artifacts/{blocked}/export")
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "authority_surface_admission_blocked"
