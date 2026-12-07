"""Behavioral checks for the Cycle Board health readout."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from polisyos.core.security.identity import PolicyOSRole
from polisyos.runtime.http.services.cycle_board_health import CycleBoardHealthProjection
from polisyos.runtime.http.services.export_replay import hash_export_projection
from tests.unit.runtime.http.test_governed_projection_api import _cycle_board_secure_client

HEALTH_PATH = "/api/v1/exports/governed-projections/cycle-board-health"
OWNER_REPORT = Path("architecture/policy_design_case/layer3_g1_search_recall_freshness.json")
PRODUCT_ROOT = Path(__file__).resolve().parents[4]


def test_cycle_board_health_preserves_scope_missingness_and_access(
    runtime_api_env, monkeypatch, tmp_path
):
    """A reader sees bounded measurements and falsified inputs stay unavailable."""
    monkeypatch.setenv("POLISYOS_GOVERNED_ARTIFACT_ROOT", str(tmp_path))
    client, headers = _cycle_board_secure_client(
        runtime_api_env,
        role=PolicyOSRole.ANALYST,
        suffix="cycle-health-analyst",
    )

    response = client.get(HEALTH_PATH, headers=headers)

    assert response.status_code == 200, response.text
    operation = runtime_api_env["app"].openapi()["paths"][HEALTH_PATH]["get"]
    assert {"200", "409"}.issubset(operation["responses"])
    conflict_media = operation["responses"]["409"]["content"]["application/problem+json"]
    assert conflict_media["schema"] == {"$ref": "#/components/schemas/RuntimeApiProblem"}
    conflict_example = conflict_media["examples"]["cycle_board_health_replay_conflict"]["value"]
    assert conflict_example["code"] == "cycle_board_health_replay_conflict"
    assert conflict_example["status"] == conflict_example["status_code"] == 409
    payload = response.json()
    assert payload["status"] == "not_established"
    assert payload["campaign"] is None
    assert payload["observation_scope"] == "operator_global_stored_g1_probe"
    assert payload["source_verification"] == "not_established"
    assert payload["current_index_freshness"] == "not_established"
    assert payload["authoritative_for"] == ["stored_g1_report_readout"]
    assert payload["may_not_use_for"] == [
        "campaign_qualification",
        "source_verification",
        "current_index_freshness",
        "search_ceiling",
        "domain_ceiling",
        "causal_interpretation",
        "closeout_authority",
        "publication_authority",
    ]
    assert sorted(signal["metric_id"] for signal in payload["signals"]) == [
        "adapter-semantic-loss",
        "demand-pull-vs-abstention",
        "envelope-expansion-rate",
        "governance-throughput",
        "search-recall@known-seeds+index-staleness",
    ]
    assert all(signal["status"] == "not_established" for signal in payload["signals"])
    assert all(signal["value"] is None for signal in payload["signals"])
    assert all(signal["denominator"] is None for signal in payload["signals"])
    assert payload["search_ceiling"] == "not_established"
    assert payload["causal_interpretation"] == "not_established"
    assert response.headers["cache-control"] == "no-store"
    missing_projection_hash = payload["projection_hash"]
    malformed = client.get(HEALTH_PATH, params={"export_projection_hash": "é"}, headers=headers)
    assert malformed.status_code == 422

    viewer, viewer_headers = _cycle_board_secure_client(
        runtime_api_env,
        role=PolicyOSRole.VIEWER,
        suffix="cycle-health-viewer",
    )
    assert viewer.get(HEALTH_PATH, headers=viewer_headers).status_code == 403
    wrong_tenant_headers = {**headers, "X-Tenant-ID": runtime_api_env["tenant_b"]}
    cross_tenant = client.get(HEALTH_PATH, headers=wrong_tenant_headers)
    assert cross_tenant.status_code == 403

    destination = tmp_path / OWNER_REPORT
    destination.parent.mkdir(parents=True)
    report_bytes = (PRODUCT_ROOT / OWNER_REPORT).read_bytes()
    report = json.loads(report_bytes)
    destination.write_bytes(report_bytes)

    response = client.get(HEALTH_PATH, headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    recall = next(s for s in payload["signals"] if s["metric_id"].startswith("search-recall@"))
    assert recall["status"] == "reported"
    assert (recall["numerator"], recall["denominator"], recall["value"]) == (0, 1, 0.0)
    assert recall["reason"] == "g1_probe_miss"
    assert recall["window_start"] is None and recall["window_end"] is None
    assert f"sha256:{sha256(report_bytes).hexdigest()}" in recall["source_refs"]
    assert payload["campaign"] is None
    assert payload["status"] == "not_established"
    assert payload["search_ceiling"] == "not_established"
    assert payload["projection_hash"] == hash_export_projection(
        {
            key: value
            for key, value in payload.items()
            if key not in {"projection_hash", "replay_address"}
        }
    )
    assert client.get(payload["replay_address"], headers=headers).status_code == 200

    with pytest.raises(ValidationError, match=r"authoritative_for\.0"):
        CycleBoardHealthProjection.model_validate_json(
            json.dumps({**payload, "authoritative_for": ["campaign_qualification"]})
        )
    off_registry = [
        {**signal, "metric_id": "unregistered-throughput"}
        if signal["metric_id"] == "governance-throughput"
        else signal
        for signal in payload["signals"]
    ]
    with pytest.raises(ValidationError, match="include each canonical G8 metric"):
        CycleBoardHealthProjection.model_validate_json(
            json.dumps({**payload, "signals": off_registry})
        )
    forged_measurement = [
        {**recall, "metric_id": signal["metric_id"], "owner": signal["owner"]}
        if signal["metric_id"] == "governance-throughput"
        else signal
        for signal in payload["signals"]
    ]
    with pytest.raises(ValidationError, match="only known-seed recall"):
        CycleBoardHealthProjection.model_validate_json(
            json.dumps({**payload, "signals": forged_measurement})
        )

    destination.unlink()
    removed = client.get(HEALTH_PATH, headers=headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["projection_hash"] == missing_projection_hash
    assert client.get(payload["replay_address"], headers=headers).status_code == 409

    report["search_recall_freshness"]["known_groundable_seed_refs"] = ["replacement-seed"]
    report["search_recall_freshness"]["missed_seed_refs"] = ["replacement-seed"]
    destination.write_text(json.dumps(report))
    substituted = client.get(HEALTH_PATH, headers=headers)
    assert substituted.status_code == 200, substituted.text
    substituted_payload = substituted.json()
    assert substituted_payload["source_verification"] == "not_established"
    assert substituted_payload["projection_hash"] != payload["projection_hash"]
    replay = client.get(payload["replay_address"], headers=headers)
    assert replay.status_code == 409
    assert replay.headers["content-type"].startswith("application/problem+json")
    assert replay.json()["code"] == conflict_example["code"]

    report["search_recall_freshness"]["missed_seed_refs"] = ["a-different-seed"]
    destination.write_text(json.dumps(report))
    changed = client.get(HEALTH_PATH, headers=headers)
    assert changed.status_code == 200, changed.text
    changed_payload = changed.json()
    changed_recall = next(
        s for s in changed_payload["signals"] if s["metric_id"].startswith("search-recall@")
    )
    assert changed_recall["status"] == "not_established"
    assert changed_recall["value"] is None
    assert changed_recall["reason"] == "g1_probe_invalid"
    assert changed_payload["search_ceiling"] == "not_established"
    assert changed_payload["source_dependency_hash"] != payload["source_dependency_hash"]
    assert changed_payload["projection_hash"] != payload["projection_hash"]
    report["search_recall_freshness"]["missed_seed_refs"] = []
    report["search_recall_freshness"]["search_recall_status"] = "pass"
    report["search_recall_freshness"]["index_freshness_status"] = "fail"
    report["search_recall_freshness"]["resolved_corpus_row_refs"] = ["fixture:resolved-row"]
    report["search_recall_freshness"]["stale_index_refs"] = ["fixture:stale-index"]
    destination.write_text(json.dumps(report))
    stale = client.get(HEALTH_PATH, headers=headers)
    assert stale.status_code == 200, stale.text
    assert stale.json()["search_ceiling"] == "not_established"
    stale_recall = next(
        s for s in stale.json()["signals"] if s["metric_id"].startswith("search-recall@")
    )
    assert stale_recall["reason"] == "g1_probe_stale"

    report["search_recall_freshness"]["resolved_corpus_row_refs"] = []
    destination.write_text(json.dumps(report))
    no_rows = client.get(HEALTH_PATH, headers=headers)
    assert no_rows.status_code == 200, no_rows.text
    no_rows_recall = next(
        s for s in no_rows.json()["signals"] if s["metric_id"].startswith("search-recall@")
    )
    assert no_rows_recall["status"] == "not_established"

    report = json.loads((PRODUCT_ROOT / OWNER_REPORT).read_bytes())
    report["search_recall_freshness"]["canonical_corpus_path"] = "other/corpus.duckdb"
    report["search_recall_freshness"]["configured_store_path"] = "other/corpus.duckdb"
    destination.write_text(json.dumps(report))
    wrong_corpus = client.get(HEALTH_PATH, headers=headers)
    assert wrong_corpus.status_code == 200, wrong_corpus.text
    wrong_corpus_recall = next(
        s for s in wrong_corpus.json()["signals"] if s["metric_id"].startswith("search-recall@")
    )
    assert wrong_corpus_recall["status"] == "not_established"


def _select_local_core_run(root: Path, selection: dict) -> str:
    raw = json.dumps(selection, sort_keys=True).encode()
    digest = sha256(raw).hexdigest()
    path = root / "cycle-board-local-history" / f"{digest}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    return f"sha256:{digest}"


def _capture_native_g4(
    context,
    *,
    tenant_id: str,
    cell_id: str,
    run_id: str,
    source_commit: str,
    remove_outcome: bool = False,
):
    from polisyos.core.artifacts import ArtifactWriteOptions
    from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo, GitInfo, ProducerInfo
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.security import tenant_scope
    from polisyos.runtime.quality.proving_ground import governed_promotion_gate as g4

    request_source = (
        PRODUCT_ROOT / "architecture/policy_design_case/layer3_g4_promotion_input_set.json"
    )
    requests = json.loads(request_source.read_bytes())["promotion_requests"]
    producer = ProducerInfo(
        component="g4",
        version=g4.LAYER3_G4_RULE_VERSION,
        git=GitInfo(commit=source_commit),
    )
    artifact_scope = ArtifactTenantContextInfo(tenant_id=tenant_id, cell_id=cell_id)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        store = context.store
        registry = build_default_registry_bundle(store, return_selected_profile=True)
        run = RunContext.start(
            store=store,
            registry_bundle=registry.bundle_ref,
            producer=producer,
            run_dir=context.core_runs_root / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        inputs = g4.build_g4_promotion_input_set(PRODUCT_ROOT, requests)
        run.add_input(
            store.put_json(
                inputs.model_dump(mode="json"),
                ArtifactWriteOptions(
                    kind="quality.g4.promotion_input_set",
                    media_type="application/json",
                    producer=producer,
                    tenant_context=artifact_scope,
                ),
                return_selected_profile=True,
            )
        )
        bundle = g4.build_layer3_g4_bundle(PRODUCT_ROOT)
        outcomes = bundle.promotion_records
        if remove_outcome:
            outcomes = outcomes[:-1]
        run.add_output(
            store.put_json(
                {
                    "rule_version": g4.LAYER3_G4_RULE_VERSION,
                    "schema_version": g4.LAYER3_G4_SCHEMA_VERSION,
                    "promotion_records": [item.model_dump(mode="json") for item in outcomes],
                },
                ArtifactWriteOptions(
                    kind="quality.g4.promotion_records",
                    media_type="application/json",
                    producer=producer,
                    tenant_context=artifact_scope,
                ),
                return_selected_profile=True,
            )
        )
        return run.finalize(status="ok")


def test_cycle_board_protected_native_window_refuses_unbound_rows_and_readers(
    runtime_api_env, monkeypatch, tmp_path
):
    """A fresh review uses the exact terminal run and the owner's full input roster."""
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _AllowOPA,
        _build_secure_client,
        _claims,
    )

    tenant = runtime_api_env["tenant_a"]
    foreign_tenant = runtime_api_env["tenant_b"]
    root = tmp_path / "governed"
    root.mkdir()
    client, cell, provider = _build_secure_client(
        runtime_api_env,
        opa_client=_AllowOPA(),
        claims_by_token={},
        raise_server_exceptions=False,
    )
    assigned = _claims(tenant_id=tenant, cell_id=cell.cell_id, jti="jwt-local-exact")
    provider.put_claim("local-exact", assigned)
    provider.put_claim(
        "local-other-tenant",
        _claims(tenant_id=foreign_tenant, cell_id=cell.cell_id, jti="jwt-local-foreign"),
    )
    provider.put_claim(
        "local-other-reviewer", assigned.model_copy(update={"sub": "unassigned-reviewer"})
    )
    provider.put_claim(
        "local-other-issuer",
        assigned.model_copy(
            update={"iss": "https://other-idp.example/realms/polisyos", "jti": "jwt-local-other"}
        ),
    )

    context = client.app.state.runtime_container.runtime_api_context
    # The two owner modules and source requests are unchanged from this baseline.
    commit = "a92bb88113b541bb79a23a377257c2d12aa2d261"
    run_id = "cycle-board-native-owner"
    current_ref = _capture_native_g4(
        context, tenant_id=tenant, cell_id=cell.cell_id, run_id=run_id, source_commit=commit
    )
    selection = {
        "version": "policyos.cycle_board.local_history.v2",
        "tenant_id": tenant,
        "cell_id": cell.cell_id,
        "reviewer_issuer": assigned.iss,
        "reviewer_sub": assigned.sub,
        "run_id": run_id,
        "source_commit": commit,
        "terminal_ref": current_ref.model_dump(mode="json"),
    }
    pin = _select_local_core_run(root, selection)
    monkeypatch.setenv("POLISYOS_GOVERNED_ARTIFACT_ROOT", str(root))
    monkeypatch.setenv("POLISYOS_CYCLE_BOARD_LOCAL_HISTORY_SHA256", pin)
    headers = {"Authorization": "Bearer local-exact", "X-Tenant-ID": tenant}
    response = client.get(HEALTH_PATH, headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["schema_version"] == "policyos.runtime.cycle_board_health.v2"
    assert payload["authoritative_for"] == ["local_owner_history_readout"]
    assert payload["status"] == payload["search_ceiling"] == "not_established"
    assert payload["campaign"] is None
    observed = {signal["metric_id"]: signal for signal in payload["signals"]}
    promotion = observed["governance-throughput"]
    assert (promotion["status"], promotion["numerator"], promotion["denominator"]) == (
        "reported",
        0,
        2,
    ), promotion
    assert promotion["window_start"] is not None
    assert promotion["window_end"] is not None
    assert str(current_ref.artifact_id) in promotion["source_refs"]
    assert all(
        signal["status"] == "not_established"
        for metric, signal in observed.items()
        if metric != "governance-throughput"
    )
    assert client.get(payload["replay_address"], headers=headers).status_code == 200

    for token, org in (
        ("local-other-tenant", foreign_tenant),
        ("local-other-reviewer", tenant),
        ("local-other-issuer", tenant),
    ):
        denied = client.get(
            HEALTH_PATH, headers={"Authorization": f"Bearer {token}", "X-Tenant-ID": org}
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["authoritative_for"] == ["stored_g1_report_readout"]
        assert str(current_ref.artifact_id) not in denied.text

    wrong_edition = {**selection, "source_commit": "b" * 40}
    monkeypatch.setenv(
        "POLISYOS_CYCLE_BOARD_LOCAL_HISTORY_SHA256", _select_local_core_run(root, wrong_edition)
    )
    refused = client.get(HEALTH_PATH, headers=headers)
    assert refused.status_code == 200, refused.text
    assert refused.json()["observation_scope"] == "operator_internal_frozen_rehearsal"
    assert all(row["status"] == "not_established" for row in refused.json()["signals"])
    assert client.get(payload["replay_address"], headers=headers).status_code == 409

    shortened_run_id = "cycle-board-owner-dropped-outcome"
    shortened_ref = _capture_native_g4(
        context,
        tenant_id=tenant,
        cell_id=cell.cell_id,
        run_id=shortened_run_id,
        source_commit=commit,
        remove_outcome=True,
    )
    shortened = {
        **selection,
        "run_id": shortened_run_id,
        "terminal_ref": shortened_ref.model_dump(mode="json"),
    }
    monkeypatch.setenv(
        "POLISYOS_CYCLE_BOARD_LOCAL_HISTORY_SHA256", _select_local_core_run(root, shortened)
    )
    incomplete = client.get(HEALTH_PATH, headers=headers)
    assert incomplete.status_code == 200, incomplete.text
    assert str(shortened_ref.artifact_id) in incomplete.text
    assert all(row["denominator"] is None for row in incomplete.json()["signals"])
