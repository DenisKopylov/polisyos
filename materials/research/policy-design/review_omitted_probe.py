"""Probe the served ordinary-offer handoff using only the signed local fixture.

From policy-engine, use the same controls as review_probe.py with the prior omitted selector.
"""

import inspect
import json
from pathlib import Path

import pytest


def _outcome(response):
    packet = response.json()
    return {
        "status": response.status_code,
        "code": packet.get("code"),
        "outcome": packet.get("outcome"),
        "job_returned": bool(packet.get("job_id")),
    }


def test_review_probe(tmp_path, monkeypatch):
    engine_root = Path(__file__).resolve().parents[3] / "policy-engine"
    monkeypatch.syspath_prepend(str(engine_root))
    monkeypatch.syspath_prepend(str(engine_root / "src"))
    from tests.unit.runtime.http import test_acquisitions as fixture

    source = fixture.served_fixture
    assert Path(inspect.getfile(fixture.AcquisitionActionService)).resolve().is_relative_to(
        engine_root / "src"
    )
    post_wire = source._ExternalTrust.post
    def original_post(trust, client, path, body, *, route, **options):
        if "acquisition-routes/" in path and body.get("human_decision_record_ref") is None:
            body = {k:v for k,v in body.items() if k!="human_decision_record_ref"}
        return post_wire(trust, client, path, body, route=route, **options)

    original_approve = source._approve_served_acquisition_request
    report = {}
    selected = None

    def approve(client, request, resource_digest, *, closure, trust, **options):
        nonlocal selected
        result = original_approve(
            client, request, resource_digest, closure=closure, trust=trust, **options
        )
        if selected is not None:
            return result

        human_ref = result[1]
        selected = (closure.route_id, resource_digest, human_ref)
        path = f"/api/v1/runs/{closure.run_id}/acquisition-routes/{closure.route_id}/execute"
        route = "/api/v1/runs/{run_id}/acquisition-routes/{route_id}/execute"
        subject = options.get("actor_subject", "acquisition-operator")
        stable = {**request.model_dump(mode="json"), "human_decision_record_ref": human_ref}
        changed = {
            **stable,
            "idempotency_key": f"{request.route_projection_hash}:{human_ref}",
        }
        for label, body in (("ui_changed_key_and_ref", changed), ("stable_key_and_ref", stable)):
            response, digest = original_post(
                trust, client, path, body, route=route, subject=subject
            )
            report[label] = {
                **_outcome(response),
                "matches_original_resource": digest == resource_digest,
            }
        return result

    def post(trust, client, path, body, *, route, **options):
        if (
            selected is None
            or "owner_slot_preview" in report
            or not path.endswith("/execute")
            or path.rsplit("/", 2)[-2] != selected[0]
        ):
            return original_post(trust, client, path, body, route=route, **options)

        route_id, expected_digest, human_ref = selected
        assert any(
            row.get("route_id") == route_id and row.get("human_decision_record_ref") == human_ref
            for row in trust.raw["acquisition_authority"]["mandates"]
        )
        preview, preview_digest = original_post(
            trust,
            client,
            path.removesuffix("/execute") + "/decision-request",
            body,
            route=route.removesuffix("/execute") + "/decision-request",
            **options,
        )
        report["owner_slot_preview"] = {
            **_outcome(preview),
            "matches_original_resource": preview_digest == expected_digest,
        }
        accepted, accepted_digest = original_post(trust, client, path, body, route=route, **options)
        preview_ref = preview.json().get("authority_decision_ref")
        accepted_ref = accepted.json().get("authority_decision_ref")
        report["owner_slot_execute"] = {
            **_outcome(accepted),
            "matches_original_resource": accepted_digest == expected_digest,
            "both_decision_refs_present": bool(preview_ref and accepted_ref),
            "same_decision_ref": bool(preview_ref and accepted_ref and preview_ref == accepted_ref),
        }
        return accepted, accepted_digest

    monkeypatch.setattr(source, "_approve_served_acquisition_request", approve)
    monkeypatch.setattr(source._ExternalTrust, "post", post)
    try:
        fixture.test_configured_ordinary_offers_keep_signed_acceptance_after_expiry(
            tmp_path, monkeypatch
        )
    finally:
        print(json.dumps(report, sort_keys=True), flush=True)
    assert "owner_slot_execute" in report
