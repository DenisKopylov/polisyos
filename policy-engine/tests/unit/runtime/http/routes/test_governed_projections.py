from __future__ import annotations


def test_unknown_projection_id_never_returns_a_governed_packet(runtime_api_env) -> None:
    response = runtime_api_env["client"].get(
        "/api/v1/exports/governed-projections/acquisition-growth-v999"
    )

    assert response.status_code == 422
    assert "availability" not in response.json()
    assert "projection_id" in response.text


def test_unknown_projection_payload_version_is_rejected(runtime_api_env) -> None:
    response = runtime_api_env["client"].get(
        "/api/v1/exports/governed-projections/engine-census",
        params={"payload_schema_version": "v99"},
    )

    assert response.status_code == 422
    assert "availability" not in response.json()


def test_v2_payload_version_is_scoped_to_acquisition_growth(runtime_api_env) -> None:
    response = runtime_api_env["client"].get(
        "/api/v1/exports/governed-projections/engine-census",
        params={"payload_schema_version": "v2"},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "governed_projection_payload_version_unsupported"
