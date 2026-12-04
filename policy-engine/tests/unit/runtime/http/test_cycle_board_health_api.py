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
