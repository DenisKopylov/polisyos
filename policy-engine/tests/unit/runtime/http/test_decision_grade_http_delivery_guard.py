"""Decision-grade bytes require a live Claim/source fence at HTTP handoff."""

from __future__ import annotations

from typing import Any

from polisyos_tests_runtime_http_conftest import (
    _record_fixture_owner,
    _runtime_api_request,
    _runtime_fixture_authority_boundary,
)

from polisyos.core.artifacts import CanonInfo, PutOptions


def test_decision_grade_and_segments_do_not_escape_generic_http_reads(
    runtime_api_env: dict[str, Any],
) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    store = ctx.store
    refs = []
    kinds = (
        "scientist.decision_grade_export",
        "scientist.decision_grade_export",
        "scientist.decision_grade_export.segment",
        "scientist.decision_grade_export.segment_index",
    )

    def payload(generation: int) -> dict[str, object]:
        return {
            "private_marker": f"protected-generation-{generation}",
            "authority_result": "authority",
            "legacy_path_disposition": "authority_path",
            "authority_boundary": _runtime_fixture_authority_boundary(),
        }

    for generation, kind in enumerate(kinds, start=1):
        refs.append(
            _runtime_api_request(
                runtime_api_env,
                store.put_json,
                payload(generation),
                PutOptions(kind=kind, media_type="application/json", canon=CanonInfo()),
                return_selected_profile=True,
            )
        )
    siblings = [
        _runtime_api_request(
            runtime_api_env,
            store.put_json,
            payload(1),
            PutOptions(kind=kind, media_type="application/json", canon=CanonInfo()),
            return_selected_profile=True,
        )
        for kind in kinds[2:]
    ]
    assert all(ref.artifact_id == refs[0].artifact_id for ref in siblings)
    _record_fixture_owner(
        store,
        *refs,
        *siblings,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    client = runtime_api_env["client"]
    for generation, (kind, ref) in enumerate(zip(kinds, refs, strict=True), start=1):
        base = f"/api/v1/artifacts/{ref.artifact_id}"
        for selected in (False, True):
            params = {"manifest_profile_sha256": ref.manifest_profile_sha256} if selected else {}
            surfaces = (
                ("", {}),
                ("content", {}),
                ("content", {"Accept": "application/octet-stream"}),
                ("download", {"Accept": "application/octet-stream"}),
                ("schema", {}),
            )
            for suffix, headers in surfaces:
                path = f"{base}/{suffix}" if suffix else base
                response = _runtime_api_request(
                    runtime_api_env, client.get, path, params=params, headers=headers
                )
                expected = (
                    (503 if not suffix or suffix == "schema" else 409) if kind == kinds[0] else 404
                )
                assert response.status_code == expected, response.text
                assert response.json()["code"] == (
                    "decision_grade_delivery_fence_unavailable"
                    if expected == 503
                    else "decision_grade_delivery_binding_invalid"
                    if expected == 409
                    else "artifact_not_found"
                )
                assert f"protected-generation-{generation}" not in response.text

    for sibling in siblings:
        path = f"/api/v1/artifacts/{sibling.artifact_id}/content"
        for params, expected in (
            ({}, 409),
            ({"manifest_profile_sha256": sibling.manifest_profile_sha256}, 404),
        ):
            response = _runtime_api_request(runtime_api_env, client.get, path, params=params)
            assert response.status_code == expected, response.text
            assert "protected-generation-1" not in response.text
