"""Exercise PUBLIC verification through the actual runtime app boundary."""

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactIntegrityError
from polisyos.core.canon import CanonSpec
from polisyos.runtime.http.app import create_runtime_api_app
from tests._helpers.artifacts import overwrite_signature_sidecar_for_test


def test_legacy_browser_token_receives_public_verifier_refusal(tmp_path: Path) -> None:
    """A forged browser token reaches the verifier without private API context."""
    app = create_runtime_api_app(cas_root=tmp_path / "cas", core_runs_root=tmp_path / "runs")
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/public-decisions/verification",
            params={"record_id": "eyJwYWNrZXQiOnt9fQ.deadbeef"},
        )
    assert response.status_code == 200
    result = response.json()
    assert result["report_authentication"] == "invalid"
    assert "client_token_not_server_issued" in result["reason_codes"]
    assert result["public_document"] is None
    assert result["promoted_record"] is None


def test_public_verification_does_not_make_private_run_routes_public(tmp_path: Path) -> None:
    """The anonymous exception is restricted to the read-only verifier route."""
    app = create_runtime_api_app(cas_root=tmp_path / "cas", core_runs_root=tmp_path / "runs")
    with TestClient(app) as client:
        response = client.get("/api/v1/runs")
    assert response.status_code == 401


def test_served_verifier_denies_signature_intent_and_counterfactual_tracks_gate(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A pending signature is not unsigned, and only its affected surface is denied."""
    from polisyos.core.artifacts import KeyPair

    pair = KeyPair.generate()
    private = tmp_path / "report-private.pem"
    private.write_bytes(pair.private_pem())
    private.chmod(0o600)
    (tmp_path / "report-public.pem").write_bytes(pair.public_pem())
    config = tmp_path / "report-issuer.json"
    config.write_text(
        json.dumps(
            {
                "issuer_id": "r9-transaction-test-issuer",
                "private_key_path": "report-private.pem",
                "trusted_keys": [
                    {
                        "public_key_path": "report-public.pem",
                        "issuer_id": "r9-transaction-test-issuer",
                        "purposes": ["public_decision_verification_record"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("POLISYOS_PUBLIC_VERIFICATION_CONFIG", str(config))
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        core_runs_root=tmp_path / "runs",
        allow_fixture_identity=False,
    )
    service = app.state.runtime_container.public_decision_verification_service
    service._store = service._store.for_tenant("tenant-r9", cell_id="cell-r9")
    store = service._store
    record_id = service.issue(
        decision_id="decision-r9",
        public_document={"title": "ordinary candidate report"},
        issued_at=datetime(2026, 10, 1, tzinfo=UTC),
        idempotency_key="pending-signature-report-operation-01",
        authenticated_subject="report-admin",
        authenticated_tenant_id="tenant-r9",
    )
    index_entry = json.loads((service._index_root / f"{record_id}.json").read_bytes())
    from polisyos.core.artifacts import ArtifactID

    record_ref = ArtifactID.model_validate(index_entry["record_artifact_ref"])
    signature = store.get_signature(record_ref)
    assert signature is not None
    expected_signature_bytes = store.get_signature_bytes(record_ref)
    expected_record_blob = store.get_bytes(record_ref)
    signature_path = store._sig_path(record_ref)
    signature_path.chmod(0o600)
    signature_path.unlink()

    publish_member = store._publish_transaction_member

    def publish_then_interrupt(stage_path, final_path, *, expected_sha256):
        result = publish_member(
            stage_path,
            final_path,
            expected_sha256=expected_sha256,
        )
        if final_path == signature_path:
            raise RuntimeError("simulated signature publication interruption")
        return result

    monkeypatch.setattr(store, "_publish_transaction_member", publish_then_interrupt)
    with pytest.raises(RuntimeError, match="signature publication interruption"):
        store.put_signature(record_ref, signature)

    ownership = store._ownership_index
    pending = ownership._read_transaction_intent(record_ref)
    assert pending is not None
    assert pending["status"] == "pending"
    assert pending["mode"] == "signature"
    assert pending["affected"]["signature_profiles"] == ["default"]
    assert pending["claims"]["default_owner"] is True
    assert ownership.is_owned_by(
        record_ref,
        tenant_id="tenant-r9",
        cell_id="cell-r9",
    )
    assert ownership._load_snapshot().generation_sha256 is not None
    assert store.get_bytes(record_ref) == expected_record_blob
    assert store.get_manifest_bytes(record_ref)
    assert signature_path.read_bytes() == expected_signature_bytes

    # Candidate-band work on another artifact remains usable under a
    # signature-only pending intent.
    from polisyos.core.artifacts import ArtifactWriteOptions

    candidate_bytes = b"unrelated candidate remains available"
    candidate_ref = store.put_bytes(
        candidate_bytes,
        ArtifactWriteOptions(kind="r9.candidate.control", media_type="application/octet-stream"),
    )
    assert store.get_bytes(candidate_ref) == candidate_bytes

    with TestClient(app) as client:
        refused = client.get(
            "/api/v1/public-decisions/verification",
            params={"record_id": record_id},
        )
        assert refused.status_code == 200
        refused_body = refused.json()
        assert refused_body["report_authentication"] == "invalid"
        assert "record_evidence_unavailable" in refused_body["reason_codes"]
        assert "record_signature_missing" not in refused_body["reason_codes"]
        assert refused_body["public_document"] is None

        # Removal probe: preserve the signed blob, manifest, signature,
        # pending intent, issued index, and owner-generation markers; remove
        # only the intent predicate. The served consumer then admits it.
        with monkeypatch.context() as removal:
            removal.setattr(
                ownership,
                "require_no_pending_transaction",
                lambda *args, **kwargs: None,
            )
            counterfactual = client.get(
                "/api/v1/public-decisions/verification",
                params={"record_id": record_id},
            ).json()
        assert counterfactual["report_authentication"] == "verified"
        assert counterfactual["public_document"] == {"title": "ordinary candidate report"}

        monkeypatch.setattr(store, "_publish_transaction_member", publish_member)
        store.put_signature(record_ref, signature)
        assert ownership._read_transaction_intent(record_ref) is None
        assert store.get_signature_bytes(record_ref) == expected_signature_bytes
        recovered = client.get(
            "/api/v1/public-decisions/verification",
            params={"record_id": record_id},
        ).json()
        assert recovered["report_authentication"] == "verified"


def _configure_verification_issuer(tmp_path, monkeypatch):
    import json

    from polisyos.core.artifacts import KeyPair

    pair = KeyPair.generate()
    private = tmp_path / "report-private.pem"
    private.write_bytes(pair.private_pem())
    private.chmod(0o600)
    (tmp_path / "report-public.pem").write_bytes(pair.public_pem())
    config = tmp_path / "report-issuer.json"
    config.write_text(
        json.dumps(
            {
                "issuer_id": "runtime-report-issuer",
                "private_key_path": "report-private.pem",
                "trusted_keys": [
                    {
                        "public_key_path": "report-public.pem",
                        "issuer_id": "runtime-report-issuer",
                        "purposes": ["public_decision_verification_record"],
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("POLISYOS_PUBLIC_VERIFICATION_CONFIG", str(config))
    return config


def test_owned_run_packet_is_redacted_issued_and_publicly_verified(
    pg_catalog_runtime_api_env, tmp_path, monkeypatch
):
    """Actual HTTP issuance resolves the private run and authenticates its projection."""
    runtime_api_env = pg_catalog_runtime_api_env
    from polisyos.core.security.identity import PolicyOSRole
    from tests._helpers.runtime_http import _record_fixture_owner
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
    )

    _configure_verification_issuer(tmp_path, monkeypatch)
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=_AllowOPA(), claims_by_token={}
    )
    provider.put_claim(
        "report-admin",
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="report-admin",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    from polisyos.core.artifacts import ArtifactID, FileSystemCAS

    with client:
        ctx = client.app.state.runtime_container.runtime_api_context
        service = client.app.state.runtime_container.public_decision_verification_service
        packet = ctx.run_index.get_run(runtime_api_env["core_run_id"]).decision_packet_ref
        run_cell_id = ctx.run_index.get_run(runtime_api_env["core_run_id"]).details.cell_id
        assert run_cell_id == cell.cell_id, (run_cell_id, cell.cell_id)
        assert packet is not None
        _record_fixture_owner(
            ctx.store,
            packet,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
        )
        missing_key = client.post(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}/public-verification-record",
            headers={"Authorization": "Bearer report-admin"},
        )
        assert missing_key.status_code == 422, missing_key.text
        assert service.issued_record_ids() == ()
        issued = client.post(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}/public-verification-record",
            headers={
                "Authorization": "Bearer report-admin",
                "Idempotency-Key": "report-route-operation-00000001",
            },
        )
        assert issued.status_code == 201, issued.text
        locator = issued.json()
        assert locator["public_path"] == f"/public/decisions/{locator['record_id']}"
        replay = client.post(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}/public-verification-record",
            headers={
                "Authorization": "Bearer report-admin",
                "Idempotency-Key": "report-route-operation-00000001",
            },
        )
        assert replay.status_code == 201, replay.text
        assert replay.json() == locator
        response = client.get(
            "/api/v1/public-decisions/verification", params={"record_id": locator["record_id"]}
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["report_authentication"] == "verified"
        assert result["cryptographic_signature"] == "valid"
        assert result["decision_id"] == runtime_api_env["core_run_id"]
        document = result["public_document"]
        assert document["run_id"] == runtime_api_env["core_run_id"]
        assert document["authority_role"] == "projection_only"
        assert document["public_export_classification"] == "public_redacted_projection"
        assert document["artifacts"]["decision_packet"]
        assert result["promoted_record"] is None
        assert set(result["dimensions"].values()) == {"not_established"}
        assert response.headers["cache-control"] == "no-store"
        refused_file = client.get(
            "/api/v1/public-decisions/verification",
            params={"record_id": locator["record_id"]},
            headers={"Accept": "application/vnd.polisyos.public-decision+json"},
        )
        assert refused_file.status_code == 409, refused_file.text
        assert "content-disposition" not in refused_file.headers
        assert refused_file.json()["code"] == "verified_public_document_not_established"
        import json

        root = runtime_api_env["cas_root"] / "runtime" / "public-verification"
        entry = json.loads((root / "issued" / f"{locator['record_id']}.json").read_bytes())
        evidence = FileSystemCAS(root / "cas")
        ref = ArtifactID.model_validate(entry["record_artifact_ref"])
        signature = evidence.get_signature(ref)
        assert signature is not None
        corrupted_signature = signature.model_copy(update={"signature_hex": "00" * 64})
        with pytest.raises(ArtifactIntegrityError, match="immutable signature sidecar conflicts"):
            evidence.put_signature(ref, corrupted_signature)
        assert evidence.get_signature(ref) == signature
        signature_path = evidence._sig_path(ref)
        original_signature_bytes = signature_path.read_bytes()
        signature_path.chmod(0o444)
        real_fsync = os.fsync
        fsync_calls = 0

        def fail_first_corruption_fsync(descriptor: int) -> None:
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 1:
                raise OSError("injected signature-corruption fsync failure")
            real_fsync(descriptor)

        with monkeypatch.context() as patches:
            patches.setattr(os, "fsync", fail_first_corruption_fsync)
            with pytest.raises(OSError, match="injected signature-corruption fsync failure"):
                overwrite_signature_sidecar_for_test(
                    evidence,
                    ref,
                    corrupted_signature,
                    tmp_root=tmp_path,
                )
        assert signature_path.read_bytes() == original_signature_bytes
        assert stat.S_IMODE(signature_path.stat().st_mode) == 0o444
        unrelated_root = tmp_path / "unrelated-cas-root"
        unrelated_root.mkdir()
        with pytest.raises(ValueError, match="CAS root must be inside"):
            overwrite_signature_sidecar_for_test(
                evidence,
                ref,
                corrupted_signature,
                tmp_root=unrelated_root,
            )
        symlink_root = tmp_path / "cas-root-symlink"
        symlink_root.symlink_to(evidence.root, target_is_directory=True)
        with pytest.raises(ValueError, match="tmp_root must not be a symlink"):
            overwrite_signature_sidecar_for_test(
                evidence,
                ref,
                corrupted_signature,
                tmp_root=symlink_root,
            )
        overwrite_signature_sidecar_for_test(
            evidence,
            ref,
            corrupted_signature,
            tmp_root=tmp_path,
        )
        assert stat.S_IMODE(signature_path.stat().st_mode) == 0o444
        refused = client.get(
            "/api/v1/public-decisions/verification", params={"record_id": locator["record_id"]}
        ).json()
        assert refused["report_authentication"] == "invalid"
        assert refused["cryptographic_signature"] == "invalid"
        assert "record_signature_invalid" in refused["reason_codes"]
        assert refused["public_document"] is None


def test_foreign_run_and_client_document_cannot_issue(runtime_api_env, tmp_path, monkeypatch):
    """A real issuer cannot be used to sign an unrelated tenant or caller body."""
    from polisyos.core.security.identity import PolicyOSRole
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
    )

    _configure_verification_issuer(tmp_path, monkeypatch)
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=_AllowOPA(), claims_by_token={}
    )
    provider.put_claim(
        "report-admin",
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="report-admin",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    with client:
        service = client.app.state.runtime_container.public_decision_verification_service
        for run_id, body in [
            (runtime_api_env["cross_tenant_run_id"], None),
            (runtime_api_env["core_run_id"], {"title": "invented", "verified": True}),
        ]:
            response = client.post(
                f"/api/v1/runs/{run_id}/public-verification-record",
                headers={
                    "Authorization": "Bearer report-admin",
                    "Idempotency-Key": "foreign-report-operation-0000001",
                },
                json=body,
            )
            assert response.status_code in {403, 422}, response.text
            assert service.issued_record_ids() == ()


def test_public_export_refusal_prevents_record_and_link_issuance(
    runtime_api_env, tmp_path, monkeypatch
):
    """A stored packet with a blocked workflow reaches the real export refusal."""
    import json

    from polisyos.core.artifacts import ArtifactID, ArtifactWriteOptions, FileSystemCAS
    from polisyos.core.run.context import RunContext
    from polisyos.core.security.identity import PolicyOSRole
    from tests._helpers.runtime_http import _record_fixture_owner
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
    )

    _configure_verification_issuer(tmp_path, monkeypatch)
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=_AllowOPA(), claims_by_token={}
    )
    provider.put_claim(
        "report-admin",
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="report-admin",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    store = FileSystemCAS(runtime_api_env["cas_root"])
    source = json.loads(
        store.get_bytes(ArtifactID.model_validate(runtime_api_env["decision_packet_artifact_id"]))
    )
    boundary = source["authority_boundary"]
    boundary["authoritative_for"] = [
        purpose for purpose in boundary["authoritative_for"] if purpose != "publication"
    ]
    boundary["may_not_use_for"].append("publication")
    for surface in ("export", "public_packet"):
        source["authority_surface_packet"]["surfaces"][surface]["authority_result"] = "blocked"
    source["run_id"] = "R_report_publication_forbidden"
    packet = store.put_json(
        source,
        ArtifactWriteOptions(kind="scientist.decision_packet", media_type="application/json"),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    _record_fixture_owner(
        store,
        packet,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
    )
    registry = store.put_json(
        {"purpose": "report-negative-source"},
        ArtifactWriteOptions(kind="core.registry_bundle", media_type="application/json"),
    )
    _record_fixture_owner(
        store,
        registry,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
    )
    run = RunContext.start(
        store=store,
        registry_bundle=registry,
        run_id=source["run_id"],
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=cell.cell_id,
    )
    run.add_output(packet)
    run.finalize(status="completed")
    with client:
        refused = client.post(
            f"/api/v1/runs/{source['run_id']}/public-verification-record",
            headers={
                "Authorization": "Bearer report-admin",
                "Idempotency-Key": "refused-report-operation-000001",
            },
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == "authority_surface_blocked"
        assert (
            client.app.state.runtime_container.public_decision_verification_service.issued_record_ids()
            == ()
        )


def test_changed_source_bytes_cannot_issue_under_unchanged_run_reference(
    pg_catalog_runtime_api_env, tmp_path, monkeypatch
):
    """Valid JSON at an owned but corrupted CAS address cannot become a new report."""
    runtime_api_env = pg_catalog_runtime_api_env
    from polisyos.core.artifacts import ArtifactID, FileSystemCAS
    from polisyos.core.security.identity import PolicyOSRole
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _align_decision_packet_owner,
        _AllowOPA,
        _build_secure_client,
        _claims,
    )

    _configure_verification_issuer(tmp_path, monkeypatch)
    client, cell, provider = _build_secure_client(
        runtime_api_env, opa_client=_AllowOPA(), claims_by_token={}
    )
    provider.put_claim(
        "report-admin",
        _claims(
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=cell.cell_id,
            jti="report-admin",
            roles=frozenset({PolicyOSRole.ADMIN}),
        ),
    )
    _align_decision_packet_owner(runtime_api_env, cell_id=cell.cell_id)
    store = FileSystemCAS(runtime_api_env["cas_root"])
    path, _ = store._paths(
        ArtifactID.model_validate(runtime_api_env["decision_packet_artifact_id"])
    )
    original = path.read_bytes()
    with client:
        loaded = client.get(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}",
            headers={"Authorization": "Bearer report-admin"},
        )
        assert loaded.status_code == 200, loaded.text
        path.chmod(0o644)
        path.write_bytes(original + b" ")
        response = client.post(
            f"/api/v1/runs/{runtime_api_env['core_run_id']}/public-verification-record",
            headers={
                "Authorization": "Bearer report-admin",
                "Idempotency-Key": "corrupt-packet-report-operation-01",
            },
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "public_document_source_unavailable"
        assert (
            client.app.state.runtime_container.public_decision_verification_service.issued_record_ids()
            == ()
        )
