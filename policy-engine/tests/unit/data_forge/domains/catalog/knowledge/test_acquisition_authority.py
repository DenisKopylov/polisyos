from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pytest
from pydantic import ValidationError

from polisyos.common.async_tools import run_coro_sync
from polisyos.core.artifacts import ensure_async_artifact_store, input_ref_from_artifact_ref
from polisyos.core.artifacts.manifest import ArtifactRef, CanonInfo, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon.canon_json import CanonSpec, from_canonical_bytes
from polisyos.core.contracts import chronology as chronology_contract
from polisyos.core.contracts import epoch as epoch_contract
from polisyos.core.contracts.fabric import DataSnapshot, DataSnapshotRef
from polisyos.data_forge.domains.catalog.knowledge import acquisition_authority as authority_module
from polisyos.data_forge.domains.catalog.knowledge.acquisition_authority import (
    DEFAULT_ACQUISITION_AUTHORITY_REGISTRY,
    AcquisitionAuthorityEntry,
    AcquisitionAuthorityError,
    AuthoritySchemaColumn,
    CanonicalAcquisitionAuthority,
    LicenseDisposition,
    LiveSourceExecutionEvidence,
    build_acquisition_authority_provision,
    build_authority_entry,
    build_authority_registry,
    build_live_source_execution_evidence,
)
from polisyos.data_forge.domains.catalog.knowledge.overlay import (
    CatalogAcquisitionOverlay,
    OverlayAdmissionError,
)
from polisyos.data_forge.domains.catalog.knowledge.variable_alignment import (
    score_variable_pair,
)
from polisyos.fabric.connectors import resolve_connection_config
from polisyos.fabric.connectors.cache import ConnectorCacheStore, TTLPolicy
from polisyos.fabric.connectors.cache.store import ResultSerializer
from polisyos.fabric.connectors.profiles.registry import SourceProfileRegistry
from polisyos.fabric.data_plane.evidence_journal import (
    AppendOnlyEvidenceJournal,
    append_fsync_jsonl,
    build_live_execution_authorization,
    content_sha256,
    resolve_linked_request_event,
    resolve_live_transport_trace,
    resolve_raw_response_body,
)
from polisyos.fabric.data_plane.orchestrator import _build_snapshot_from_evidence_async
from polisyos.fabric.evidence import (
    build_evidence_bundle,
    persist_evidence_bundle,
    persist_provenance_graph,
)
from polisyos.fabric.provenance.core import ProvenanceCoreGraph
from polisyos.ir.connectors import (
    DataVersion,
    FetchRequest,
    FetchResult,
    QualityTier,
    VersionStrategy,
)
from polisyos.runtime.quality import chronology_qualification, semantic_epoch, substrate_registry
from polisyos.runtime.quality.acquisition_executor import (
    AdmissionPassport,
    AdmissionStatus,
    SemanticEpochAdmissionResolutionError,
    admit_acquisition_with_production_semantic_epoch,
    build_admission_passport,
    revalidate_admission_passport,
)
from tests._helpers.acquisition_production import (
    _authority_family_receipt as _family_receipt,
)
from tests._helpers.acquisition_production import (
    _baseline,
    _entry,
    _resolver,
    _sha,
    _write_family_receipt,
    _write_l5,
    _write_provision,
)
from tests._helpers.semantic_epoch_native import _semantic_handshake


def _live_semantic_handshake(
    store: FileSystemCAS, evidence: object, *, authority: CanonicalAcquisitionAuthority
):
    manifest = store.get_manifest(evidence.normalized_data_artifact_id)
    source_ref = ArtifactRef(
        artifact_id=manifest.artifact_id,
        kind=manifest.kind,
        media_type=manifest.media_type,
    )
    return _semantic_handshake(store, source_ref=source_ref, authority=authority)


def _put_epoch_evidence(
    store: FileSystemCAS,
    payload: bytes,
    *,
    kind: str,
    canon: CanonInfo | None = None,
) -> ArtifactRef:
    return store.put_bytes(
        payload,
        ArtifactWriteOptions(
            kind=kind,
            media_type="application/vnd.polisyos.epoch+json",
            canon=canon,
        ),
    )


def _unaligned_usd_entry() -> AcquisitionAuthorityEntry:
    """Build the generic last-mile edge for a catalog row without field alignment."""

    score = score_variable_pair(
        left_name="government.balance",
        right_name="gov_balance",
        left_unit="usd",
        right_unit="usd",
    )
    values = _entry().model_dump(mode="python", exclude={"entry_id"})
    values["schema_columns"] = tuple(
        AuthoritySchemaColumn.model_validate(column) for column in values["schema_columns"]
    )
    values.update(
        {
            "catalog_raw_variable": "GC.BAL.CASH.CD",
            "raw_unit": "usd",
            "canonical_unit": "usd",
            "alignment_method": "semantic",
            "alignment_confidence": score.overall_score,
            "evidence_refs": (
                "repo://production_data/catalog.duckdb#ds_metric_bindings/gov_balance",
                "repo://src/polisyos/data_forge/domains/catalog/knowledge/"
                "variable_alignment.py#score_variable_pair",
            ),
            "title": "Acquired fiscal balance in current US dollars",
            "description": "Owner-measured government cash balance in current US dollars.",
        }
    )
    return build_authority_entry(**values)


def _unaligned_usd_resolver(
    repo_root: Path,
    *,
    source_title: str = "Fiscal balance, cash surplus/deficit (current US$)",
    authority_entry: AcquisitionAuthorityEntry | None = None,
) -> tuple[CanonicalAcquisitionAuthority, AcquisitionAuthorityEntry]:
    baseline = _baseline(repo_root)
    con = duckdb.connect(str(baseline))
    try:
        con.execute(
            "DELETE FROM ds_variable_alignments WHERE dataset_id = ?", ["source-worldbank-balance"]
        )
        con.execute(
            "UPDATE ds_datasets SET title = ?, description = ? WHERE id = ?",
            [
                source_title,
                "Cash surplus or deficit in the unit named by the source title.",
                "source-worldbank-balance",
            ],
        )
        con.execute(
            "UPDATE ds_distributions SET source_locator = ? WHERE id = ?",
            ["GC.BAL.CASH.CD", "source-worldbank-balance-json"],
        )
        con.execute(
            "UPDATE ds_metric_bindings SET request_dataset_id = ? WHERE dataset_id = ?",
            ["GC.BAL.CASH.CD", "source-worldbank-balance"],
        )
    finally:
        con.close()
    l5 = _write_l5(repo_root)
    entry = authority_entry or _unaligned_usd_entry()
    registry = build_authority_registry(
        baseline_content_sha256=_sha(baseline),
        l5_measurement_registry_sha256=_sha(l5),
        entries=(entry,),
    )
    registry_path = repo_root / DEFAULT_ACQUISITION_AUTHORITY_REGISTRY
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text(
        json.dumps(registry.model_dump(mode="json"), sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    _write_provision(
        repo_root,
        baseline=baseline,
        l5_path=l5,
        baseline_owner_ref="repo://catalog/catalog.duckdb",
    )
    return (
        CanonicalAcquisitionAuthority.from_provision(
            repo_root=repo_root,
            baseline_path=baseline,
        ),
        entry,
    )


def test_acquisition_authority_supplies_epoch_service_and_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production composition invokes the epoch service and refuses unresolved L5 provenance."""

    authority, _, store, live_source_execution, _, _ = _live_execution_fixture(
        tmp_path / "acquisition"
    )
    raw_ref = live_source_execution.raw_evidence_ref
    lex_path = tmp_path / "lex-owner.duckdb"
    with duckdb.connect(str(lex_path)) as con:
        con.execute(
            """
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amended_doc_id VARCHAR,
                target_anchor VARCHAR,
                effective_from VARCHAR,
                created_at TIMESTAMP
            )
            """
        )
        con.execute(
            """
            CREATE TABLE lex_facts (
                doc_id VARCHAR,
                jurisdiction VARCHAR,
                top_domain VARCHAR
            )
            """
        )
    monkeypatch.setattr(substrate_registry, "DEFAULT_L3_LEX_KG_PATH", lex_path)

    repo_root = Path(__file__).resolve().parents[6]
    facet_registry = semantic_epoch.load_facet_registry(
        repo_root / "architecture/policy_design_case/layer3_gy_semantic_facet_registry.json"
    )
    facet_source_refs: dict[str, ArtifactRef] = {}
    for registration in facet_registry.registrations:
        ref = _put_epoch_evidence(
            store,
            epoch_contract.canonical_epoch_bytes({"semantic_value": registration.facet_id}),
            kind="epoch.semantic_facet_source.v1",
            canon=epoch_contract.epoch_canon_info(),
        )
        assert str(ref.artifact_id) == registration.source_binding_ref
        facet_source_refs[registration.source_binding_ref] = ref

    coordinate_refs = {
        "valid_effect": _put_epoch_evidence(
            store,
            b"2025-01-01",
            kind="epoch.coordinate.valid-date.v1",
        ),
        "visibility_knowledge_cutoff": _put_epoch_evidence(
            store,
            b"2025-02-01T00:00:00Z",
            kind="epoch.coordinate.knowledge-time.v1",
        ),
        "purpose_admission_cutoff": _put_epoch_evidence(
            store,
            b"2025-02-02T00:00:00Z",
            kind="epoch.coordinate.admission-time.v1",
        ),
    }
    scope = semantic_epoch.build_epoch_scope_identity(
        schema_profile="polisyos.epoch.policy-scope.v1",
        identity_bytes=epoch_contract.canonical_epoch_bytes(
            {"domain": "public-finance", "jurisdiction": "UA"}
        ),
    )
    assert scope.scope_identity_ref == (
        "sha256:2c12cbc4f9ededd46ade04b8f40249b9ac59fd0255bdbdb8341fd38e3f44b72d"
    )
    calls: list[semantic_epoch.EpochResolutionQuery] = []
    qualification_calls: list[
        tuple[
            chronology_qualification.NativeChronologyAuthorityAdapter,
            chronology_contract.NativeChronologyQuery,
        ]
    ] = []
    original_prepare = semantic_epoch.SemanticEpochService.prepare_acquisition_candidate
    original_finalize = semantic_epoch.SemanticEpochService.finalize_admitted_epoch
    original_qualify = chronology_qualification.QualificationConsumer.qualify
    admitted_graphs: list[epoch_contract.AdmittedAcquisitionBoundaryEvidence] = []

    def observed_finalize(
        self: semantic_epoch.SemanticEpochService,
        *,
        prepared_epoch_ref: ArtifactRef,
        admitted_boundary_evidence_ref: ArtifactRef,
    ) -> semantic_epoch.PersistedSemanticEpochProductionReceipt:
        admitted_mapping = epoch_contract.load_verified_epoch_statement(
            store=store,
            ref=admitted_boundary_evidence_ref,
            expected_kind="epoch.admitted_acquisition_boundary_evidence",
        )
        admitted = epoch_contract.AdmittedAcquisitionBoundaryEvidence.model_validate(
            admitted_mapping
        )
        candidate_mapping = epoch_contract.load_verified_epoch_statement(
            store=store,
            ref=admitted.semantic_candidate_ref,
            expected_kind="epoch.acquisition_semantic_boundary_candidate",
        )
        candidate = epoch_contract.AcquisitionSemanticBoundaryCandidateStatement.model_validate(
            candidate_mapping
        )
        assert candidate.source_record_ref.artifact_id == (
            live_source_execution.normalized_data_artifact_id
        )
        passport_mapping = epoch_contract.load_verified_epoch_statement(
            store=store,
            ref=admitted.passport_ref,
            expected_kind="epoch.acquisition_passport_snapshot",
        )
        assert semantic_epoch._live_source_candidate_graph_matches(
            store, candidate, passport_mapping
        )
        raw_source_ref = live_source_execution.raw_artifact_ref
        assert raw_source_ref is not None
        assert not semantic_epoch._live_source_candidate_graph_matches(
            store,
            candidate.model_copy(update={"source_record_ref": raw_source_ref}),
            passport_mapping,
        )
        legacy_live = _rebuild_live_evidence(live_source_execution, raw_artifact_ref=None)
        assert legacy_live.schema_version == "polisyos.data_forge.live_source_execution_evidence.v1"
        legacy_passport = AdmissionPassport.model_validate(passport_mapping).model_copy(
            update={"live_source_execution": legacy_live}
        )
        legacy_passport = legacy_passport.model_copy(
            update={"passport_id": legacy_passport.recomputed_passport_id()}
        )
        legacy_mapping = legacy_passport.model_dump(mode="json")
        AdmissionPassport.model_validate(legacy_mapping)
        legacy_refused = not semantic_epoch._live_source_candidate_graph_matches(
            store, candidate, legacy_mapping
        )

        # These live leaves can be resolved independently of the still-unresolved
        # L5 relation. Removing each leaf's codec must affect its actual reader.
        snapshot_ref, snapshot_mapping = semantic_epoch._load_owner_projection_mapping(
            store, live_source_execution.data_snapshot_ref
        )
        snapshot = semantic_epoch.contracts.DataSnapshot.model_validate(snapshot_mapping)
        bundle_ref, bundle_mapping = semantic_epoch._load_owner_projection_mapping(
            store, live_source_execution.evidence_bundle_ref
        )
        bundle = semantic_epoch.contracts.EvidenceBundle.model_validate(bundle_mapping)
        assert snapshot.evidence_ref is not None and snapshot.quality_report_ref is not None
        assert bundle.provenance_ref is not None
        provenance_id = bundle.provenance_ref.artifact_id
        original_get_bytes = store.get_bytes

        def without_provenance(selector: object) -> bytes:
            if str(getattr(selector, "artifact_id", selector)) == provenance_id:
                raise FileNotFoundError("controlled provenance removal")
            return original_get_bytes(selector)

        with monkeypatch.context() as local:
            local.setattr(store, "get_bytes", without_provenance)
            missing_provenance_refused = not semantic_epoch._live_source_candidate_graph_matches(
                store, candidate, passport_mapping
            )
        assert (legacy_refused, missing_provenance_refused) == (True, True)
        assert semantic_epoch._selected_cas_ref_matches_owner_projection(
            snapshot_ref, live_source_execution.data_snapshot_ref
        )
        assert semantic_epoch._selected_cas_ref_matches_owner_projection(
            bundle_ref, live_source_execution.evidence_bundle_ref
        )
        live_refs = (
            live_source_execution.data_snapshot_ref,
            live_source_execution.evidence_bundle_ref,
            snapshot.quality_report_ref,
            snapshot.data_ref,
            *bundle.sources,
        )
        original_codec = epoch_contract.acquisition_artifact_codec
        for ref in live_refs:
            assert ref.manifest_profile_sha256 is not None
            assert (
                semantic_epoch._load_selected_acquisition_mapping(
                    store, ref, expected_kind=ref.kind
                )
                is not None
            )
            with monkeypatch.context() as local:
                local.setattr(
                    epoch_contract,
                    "acquisition_artifact_codec",
                    lambda actual_kind, *, media_type=None, expected=ref: (
                        None
                        if actual_kind == expected.kind and media_type == expected.media_type
                        else original_codec(actual_kind, media_type=media_type)
                    ),
                )
                with pytest.raises(ValueError, match="selector is not established"):
                    semantic_epoch._load_selected_acquisition_mapping(
                        store, ref, expected_kind=ref.kind
                    )

        # The declared b35 provenance target has no established owner resolver.
        # Record the exact ref visited by the real graph; do not alias it to a row.
        seen_refs: list[ArtifactRef] = []
        original_ref_graph = semantic_epoch._artifact_ref_graph

        def observe_ref_graph(value: object) -> tuple[ArtifactRef, ...]:
            refs = original_ref_graph(value)
            seen_refs.extend(refs)
            return refs

        with monkeypatch.context() as local:
            local.setattr(semantic_epoch, "_artifact_ref_graph", observe_ref_graph)
            assert semantic_epoch._resolve_selected_reference_graph(store, admitted) is None
        assert any(
            ref.kind == "l5.schema_regime_scope_relation"
            and str(ref.artifact_id)
            == "sha256:b35defc2e3214b6baf41ed33e2fff808639059cb0f0ba31d56125765e74548ca"
            for ref in seen_refs
        )
        codec = epoch_contract.acquisition_artifact_codec(
            "l5.schema_regime_scope_relation", media_type="application/json"
        )
        assert codec is not None and codec.payload_format == "unresolved_reference"
        admitted_graphs.append(admitted)
        return original_finalize(
            self,
            prepared_epoch_ref=prepared_epoch_ref,
            admitted_boundary_evidence_ref=admitted_boundary_evidence_ref,
        )

    def observed_prepare(
        self: semantic_epoch.SemanticEpochService,
        *,
        query: semantic_epoch.EpochResolutionQuery,
        candidate_ref: ArtifactRef,
    ) -> semantic_epoch.PreparedSemanticEpoch:
        calls.append(query)
        return original_prepare(self, query=query, candidate_ref=candidate_ref)

    monkeypatch.setattr(
        semantic_epoch.SemanticEpochService,
        "prepare_acquisition_candidate",
        observed_prepare,
    )
    monkeypatch.setattr(
        semantic_epoch.SemanticEpochService,
        "finalize_admitted_epoch",
        observed_finalize,
    )

    def observed_qualify(
        self: chronology_qualification.QualificationConsumer,
        *,
        adapter: chronology_qualification.NativeChronologyAuthorityAdapter,
        request: chronology_contract.NativeChronologyQuery,
    ) -> chronology_contract.NativeChronologyQualificationResult:
        qualification_calls.append((adapter, request))
        return original_qualify(self, adapter=adapter, request=request)

    monkeypatch.setattr(
        chronology_qualification.QualificationConsumer,
        "qualify",
        observed_qualify,
    )

    admission_args: dict[str, Any] = {
        "repo_root": repo_root,
        "source_owner_root": (repo_root / "production_data").resolve().parent,
        "epoch_id": 1,
        "raw_evidence_ref": raw_ref,
        "artifact_store": store,
        "authority": authority,
        "overlay_path": tmp_path / "acquisition-overlay.duckdb",
        "epoch_history_root": tmp_path / "epoch-history",
        "epoch_scope_identity": scope,
        "authority_purpose": "publication",
        "valid_effect_coordinate_evidence_ref": coordinate_refs["valid_effect"],
        "visibility_knowledge_cutoff_evidence_ref": coordinate_refs["visibility_knowledge_cutoff"],
        "purpose_admission_cutoff_evidence_ref": coordinate_refs["purpose_admission_cutoff"],
        "facet_source_refs": facet_source_refs,
        "live_source_execution": live_source_execution,
    }
    wrong_owner = tmp_path / "unavailable-data-owner"
    wrong_owner.mkdir()
    with pytest.raises(SemanticEpochAdmissionResolutionError, match="resolver_unavailable"):
        admit_acquisition_with_production_semantic_epoch(
            **(admission_args | {"source_owner_root": wrong_owner})
        )
    assert calls == []
    receipt = admit_acquisition_with_production_semantic_epoch(**admission_args)

    assert len(calls) == 1
    assert len(admitted_graphs) == 1
    assert calls[0].scope_identity == scope
    assert calls[0].authority_purpose == "publication"
    # Full graph refusal precedes chronology qualification and policy admission.
    assert qualification_calls == []
    assert isinstance(receipt, semantic_epoch.PersistedSemanticEpochProductionReceipt)
    assert receipt.status == "not_established"
    assert receipt.failure_codes == ("epoch_scope_unresolved",)
    assert receipt.epoch_ref is None
    assert receipt.semantic_manifest_ref is None


def _live_execution_fixture(
    tmp_path: Path,
    *,
    carrier_updates: dict[str, object] | None = None,
):
    """Build one fully content-bound, network-free WDI execution fixture."""

    from polisyos.data_forge.domains.catalog.knowledge import acquisition_authority

    repo_root = tmp_path / "repo"
    entry = _entry()
    attempt_id = "n13b-worldbank-government-balance-001"
    family_receipt = _family_receipt(attempt_id)
    if carrier_updates:
        carrier = dict(family_receipt["dry_run_attempts"][0])
        carrier.update(carrier_updates)
        family_receipt["dry_run_attempts"] = [carrier]
    receipt_provision = _write_family_receipt(
        repo_root,
        entry_id=entry.entry_id,
        attempt_id=attempt_id,
        receipt=family_receipt,
    )
    resolver, entry = _resolver(
        repo_root,
        authority_entry=entry,
        live_harness_receipts=(receipt_provision,),
    )
    resolved = resolver.resolve(entry.entry_id)
    store = FileSystemCAS(tmp_path / "cas")
    raw_body = json.dumps(
        [
            {"page": 1, "pages": 1, "per_page": 1000, "total": 2},
            [
                {
                    "countryiso3code": "UKR",
                    "country": {"id": "UA", "value": "Ukraine"},
                    "indicator": {
                        "id": "GC.BAL.CASH.GD.ZS",
                        "value": "Cash surplus/deficit (% of GDP)",
                    },
                    "date": "2023",
                    "value": -18.2,
                    "unit": "% of GDP",
                    "decimal": 1,
                },
                {
                    "countryiso3code": "UKR",
                    "country": {"id": "UA", "value": "Ukraine"},
                    "indicator": {
                        "id": "GC.BAL.CASH.GD.ZS",
                        "value": "Cash surplus/deficit (% of GDP)",
                    },
                    "date": "2024",
                    "value": -17.1,
                    "unit": "% of GDP",
                    "decimal": 1,
                },
            ],
        ],
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    raw_sha256 = "sha256:" + hashlib.sha256(raw_body).hexdigest()
    raw_artifact = store.put_bytes(
        raw_body,
        ArtifactWriteOptions(
            kind="fabric.acquisition.raw_evidence",
            media_type="application/json",
        ),
        return_selected_profile=True,
    )
    request = {
        "authority_entry_id": entry.entry_id,
        "authority_registry_content_sha256": resolved.registry_content_sha256,
        "variable_id": entry.target_variable,
        "source_lane": entry.source_lane,
        "dataset_id": entry.landing_dataset_id,
        "distribution_id": entry.landing_distribution_id,
        "connector_id": resolved.registration.connector_id,
        "profile_id": resolved.registration.source_profile_id,
        "request_dataset_id": resolved.registration.request_dataset_id,
        "request_variables": [resolved.registration.request_dataset_id],
        "filters": {"country": ["UKR"]},
        "date_start": "2023-01-01",
        "date_end": "2024-12-31",
        "page_size": 1000,
        "schema_contract": entry.schema_projection(),
    }
    profile = SourceProfileRegistry.get_instance().get("worldbank_wdi")
    assert profile is not None
    baseline_sha256 = _sha(resolver.baseline_path)
    authorization = build_live_execution_authorization(
        attempt_id=attempt_id,
        connector_id="worldbank.wdi",
        request_dataset_id="GC.BAL.CASH.GD.ZS",
        request=request,
        schema_contract=entry.schema_projection(),
        source_profile=profile,
        baseline_sha256=baseline_sha256,
        family_receipt=family_receipt,
        max_response_bytes=65_536,
        max_decompressed_bytes=65_536,
    )
    journal = AppendOnlyEvidenceJournal(tmp_path / "journal.jsonl")
    request_ref = journal.append_request(attempt_id=attempt_id, request=request)
    transport_ref = journal.append_transport_attempt(
        attempt_id=attempt_id,
        request_ref=request_ref,
        connector_id="worldbank.wdi",
        url=("https://api.worldbank.org/v2/country/UKR/indicator/GC.BAL.CASH.GD.ZS"),
        params={
            "date": "2023:2024",
            "format": "json",
            "page": "1",
            "per_page": "1000",
        },
    )
    journal.append_heartbeat(
        attempt_id=attempt_id,
        phase="attempt_started",
        progress_bytes=0,
        elapsed_seconds=0.0,
    )
    journal.append_heartbeat(
        attempt_id=attempt_id,
        phase="response_headers",
        progress_bytes=0,
        elapsed_seconds=0.1,
    )
    journal.append_heartbeat(
        attempt_id=attempt_id,
        phase="body_progress",
        progress_bytes=len(raw_body),
        elapsed_seconds=0.2,
    )
    raw_ref = journal.append_raw_evidence(
        attempt_id=attempt_id,
        request_ref=request_ref,
        transport_ref=transport_ref,
        payload=raw_body,
        status_code=200,
        response_headers={"content-type": "application/json"},
        budget=authorization.budget,
    )
    normalized = pd.DataFrame(
        [
            {
                "country_code": "UKR",
                "country_name": "Ukraine",
                "indicator_id": "GC.BAL.CASH.GD.ZS",
                "indicator_name": "Cash surplus/deficit (% of GDP)",
                "year": 2023,
                "value": -18.2,
                "unit": "% of GDP",
                "decimal": 1,
            },
            {
                "country_code": "UKR",
                "country_name": "Ukraine",
                "indicator_id": "GC.BAL.CASH.GD.ZS",
                "indicator_name": "Cash surplus/deficit (% of GDP)",
                "year": 2024,
                "value": -17.1,
                "unit": "% of GDP",
                "decimal": 1,
            },
        ]
    )
    fetched_at = datetime.now(UTC)
    result = FetchResult(
        data=normalized,
        row_count=len(normalized),
        schema_id="worldbank.wdi.generic",
        schema_version="2.0.0",
        version=DataVersion(
            strategy=VersionStrategy.CONTENT_HASH,
            value=raw_sha256,
            timestamp=fetched_at,
            content_hash=raw_sha256,
        ),
        fetched_at=fetched_at,
        completeness=1.0,
        quality_tier=QualityTier.GOLD,
        has_more=False,
        next_page_token=None,
    )
    request = FetchRequest(
        dataset_id=resolved.registration.request_dataset_id,
        date_start=datetime(2023, 1, 1, tzinfo=UTC),
        date_end=datetime(2024, 12, 31, tzinfo=UTC),
        filters=(("country", ("UKR",)),),
        page_size=1000,
        retryable=False,
    )
    connection_config = replace(
        resolve_connection_config(profile),
        timeout_seconds=max(1, int(authorization.budget.timeout_seconds)),
        max_retries=1,
        max_connections=1,
    )
    with ConnectorCacheStore(store, TTLPolicy(ttl=timedelta(hours=1))) as cache:
        metadata = cache.put(
            request,
            result,
            connector_id="worldbank.wdi",
            source_config=connection_config,
            classification="public",
        )
    data_ref = metadata.payload_ref
    assert data_ref is not None
    provenance_ref = persist_provenance_graph(
        store,
        ProvenanceCoreGraph(graph_id="fixture-live-acquisition"),
        inputs=[input_ref_from_artifact_ref(data_ref, role="fabric.ingestion.payload")],
        return_selected_profile=True,
    )
    evidence_bundle_ref = persist_evidence_bundle(
        store,
        build_evidence_bundle(
            sources=[data_ref],
            notes=["network-free WDI fixture"],
            provenance_ref=provenance_ref,
        ),
        return_selected_profile=True,
    )
    snapshot_ref = run_coro_sync(
        _build_snapshot_from_evidence_async(
            store=ensure_async_artifact_store(store),
            evidence_ref=evidence_bundle_ref,
            datasets_fetched=1,
            source="test",
        )
    )
    assert snapshot_ref is not None
    live_evidence = acquisition_authority.build_live_source_execution_evidence(
        authorization=authorization,
        family_receipt=family_receipt,
        request_ref=request_ref,
        raw_evidence_ref=raw_ref,
        transport_trace=resolve_live_transport_trace(raw_ref),
        raw_artifact_id=str(raw_artifact.artifact_id),
        raw_artifact_ref=raw_artifact,
        evidence_bundle_ref=evidence_bundle_ref,
        data_snapshot_ref=snapshot_ref,
        normalized_data_artifact_id=str(data_ref.artifact_id),
        variable_count=1,
        page_count=1,
        baseline_before_sha256=baseline_sha256,
        baseline_after_sha256=baseline_sha256,
        raw_body_sha256=raw_sha256,
        normalized_result_content_sha256=raw_sha256,
    )
    return resolver, entry, store, live_evidence, family_receipt, result


def test_authority_resolves_catalog_license_l5_and_registration(tmp_path: Path) -> None:
    resolver, entry = _resolver(tmp_path)

    resolved = resolver.resolve(entry.entry_id)

    assert resolved.license_disposition is LicenseDisposition.ADMISSIBLE_OPEN
    assert resolved.registration.connector_id == "worldbank.wdi"
    assert resolved.registration.request_dataset_id == "GC.BAL.CASH.GD.ZS"
    assert resolved.field_binding.canonical_variable == "government.balance"
    assert resolved.l5_trust.family_id == "macro_state"
    assert resolved.l5_trust.trust_cap == 1.0
    assert resolved.effective_authority_score == 0.8
    assert resolved.license_authority_ref == (
        "repo://catalog/catalog.duckdb#ds_datasets/source-worldbank-balance/access_license"
    )


def test_warm_authority_resolve_bounds_exact_entry_id_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver, entry = _resolver(tmp_path)
    entry_id = entry.entry_id
    original = resolver.resolve(entry_id)
    fields = entry.model_dump(mode="python", exclude={"entry_id"})
    distractors = tuple(
        build_authority_entry(**(fields | {"title": f"Other registry entry {index}"}))
        for index in range(255)
    )
    registry = build_authority_registry(
        baseline_content_sha256=resolver.provision.baseline_content_sha256,
        l5_measurement_registry_sha256=resolver.provision.l5_measurement_registry_content_sha256,
        entries=(entry, *distractors),
    )
    registry_bytes = registry.model_dump_json().encode()
    resolver.registry_path.write_bytes(registry_bytes)
    selected = resolver.resolve(entry_id)
    assert selected == original.model_copy(
        update={"registry_content_sha256": registry.content_sha256}
    )

    read_entry_attribute = AcquisitionAuthorityEntry.__getattribute__
    file_sha256 = authority_module._file_sha256
    entry_id_reads = 0
    registry_digests = []

    def count_entry_id_reads(row: AcquisitionAuthorityEntry, name: str) -> Any:
        nonlocal entry_id_reads
        if name == "entry_id":
            entry_id_reads += 1
        return read_entry_attribute(row, name)

    def count_registry_digests(path: Path) -> str:
        digest = file_sha256(path)
        if path == resolver.registry_path:
            registry_digests.append(digest)
        return digest

    monkeypatch.setattr(AcquisitionAuthorityEntry, "__getattribute__", count_entry_id_reads)
    monkeypatch.setattr(authority_module, "_file_sha256", count_registry_digests)
    probe_limit = len(registry.entries).bit_length() + 1

    assert resolver.resolve(entry_id) == selected
    assert 0 < entry_id_reads <= probe_limit
    for digit in ("0", "f"):
        entry_id_reads = 0
        missing_id = "acquisition-authority:sha256:" + digit * 64
        with pytest.raises(AcquisitionAuthorityError) as absent:
            resolver.resolve(missing_id)
        assert absent.value.code == "authority_entry_unresolved"
        assert 0 < entry_id_reads <= probe_limit
    expected_digest = f"sha256:{hashlib.sha256(registry_bytes).hexdigest()}"
    assert registry_digests == [expected_digest] * 3


def test_authority_derives_missing_catalog_field_edge_through_generic_alignment(
    tmp_path: Path,
) -> None:
    resolver, entry = _unaligned_usd_resolver(tmp_path)

    resolved = resolver.resolve(entry.entry_id)

    expected_score = score_variable_pair(
        left_name="government.balance",
        right_name="gov_balance",
        left_unit="usd",
        right_unit="usd",
    )
    assert resolved.registration.request_dataset_id == "GC.BAL.CASH.CD"
    assert resolved.field_binding.canonical_variable == "government.balance"
    assert resolved.field_binding.alignment_method == "semantic"
    assert resolved.field_binding.alignment_confidence == expected_score.overall_score
    assert resolved.field_binding.calibrated_alignment_confidence == pytest.approx(
        0.5 + (0.5 * expected_score.overall_score)
    )


def test_authority_rejects_missing_edge_alignment_inflation_and_catalog_unit_mismatch(
    tmp_path: Path,
) -> None:
    entry = _unaligned_usd_entry()
    values = entry.model_dump(mode="python", exclude={"entry_id"})
    values["schema_columns"] = tuple(
        AuthoritySchemaColumn.model_validate(column) for column in values["schema_columns"]
    )
    values["alignment_confidence"] = float(entry.alignment_confidence) + 0.01
    inflated = build_authority_entry(**values)
    resolver, inflated = _unaligned_usd_resolver(
        tmp_path / "inflated",
        authority_entry=inflated,
    )
    with pytest.raises(
        AcquisitionAuthorityError,
        match="authority_alignment_owner_drift",
    ):
        resolver.resolve(inflated.entry_id)

    mismatch, entry = _unaligned_usd_resolver(
        tmp_path / "unit-mismatch",
        source_title="Cash surplus/deficit (% of GDP)",
    )
    with pytest.raises(AcquisitionAuthorityError, match="catalog_unit_mismatch"):
        mismatch.resolve(entry.entry_id)


def test_live_license_ref_uses_logical_owner_for_external_baseline(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "worktree"
    baseline = _baseline(tmp_path / "main-tree")
    l5 = _write_l5(repo_root)
    entry = _entry()
    registry = build_authority_registry(
        baseline_content_sha256=_sha(baseline),
        l5_measurement_registry_sha256=_sha(l5),
        entries=(entry,),
    )
    path = repo_root / DEFAULT_ACQUISITION_AUTHORITY_REGISTRY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            registry.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    _write_provision(
        repo_root,
        baseline=baseline,
        l5_path=l5,
        baseline_owner_ref=("repo://production_data/snapshot/dataset_catalog.duckdb"),
    )
    resolver = CanonicalAcquisitionAuthority.from_provision(
        repo_root=repo_root,
        baseline_path=baseline,
    )

    resolved = resolver.resolve(entry.entry_id)

    assert resolved.license_authority_ref == (
        "repo://production_data/snapshot/dataset_catalog.duckdb"
        "#ds_datasets/source-worldbank-balance/access_license"
    )


def test_live_execution_evidence_reopens_raw_and_normalized_carriers(
    tmp_path: Path,
) -> None:
    resolver, entry, store, evidence, _, expected = _live_execution_fixture(tmp_path)

    resolved_result = resolver.resolve_live_source_execution(
        entry.entry_id,
        evidence,
        artifact_store=store,
    )

    assert resolved_result.version.content_hash == evidence.raw_body_sha256
    assert resolved_result.data.equals(expected.data)
    assert evidence.call_count == 1
    assert evidence.variable_count == 1
    assert evidence.page_count == 1


def test_live_execution_replay_requires_the_same_registered_transport_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.fabric.connectors.sources.world_bank import WorldBankConnector

    resolver, entry, store, evidence, _, expected = _live_execution_fixture(tmp_path)
    admitted_result = resolver.resolve_live_source_execution(
        entry.entry_id,
        evidence,
        artifact_store=store,
    )
    assert admitted_result.data.equals(expected.data)

    monkeypatch.setattr(WorldBankConnector, "live_acquisition_transport", None)

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_transport_owner_missing",
    ):
        resolver.resolve_live_source_execution(
            entry.entry_id,
            evidence,
            artifact_store=store,
        )


def test_live_execution_reopens_carriers_through_guarded_verifiable_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.artifacts.backends.config import (
        with_ambient_ownership_enforcement_if_supported,
    )
    from polisyos.runtime.http.resilience import guard_runtime_cas

    resolver, entry, store, evidence, _, expected = _live_execution_fixture(tmp_path)
    ambient_store = with_ambient_ownership_enforcement_if_supported(store)
    original_verify = ambient_store.verify
    verified_refs: list[object] = []

    def verify_selected(ref: object):
        verified_refs.append(ref)
        return original_verify(ref)

    monkeypatch.setattr(ambient_store, "verify", verify_selected)
    guarded_store = guard_runtime_cas(ambient_store)
    try:
        report = guarded_store.verify(evidence.raw_artifact_ref)
        assert report.ok is True
        assert verified_refs == [evidence.raw_artifact_ref]

        resolved_result = resolver.resolve_live_source_execution(
            entry.entry_id,
            evidence,
            artifact_store=guarded_store,
        )
    finally:
        guarded_store.close()

    assert resolved_result.version.content_hash == evidence.raw_body_sha256
    assert resolved_result.data.equals(expected.data)
    assert evidence.call_count == 1
    assert evidence.variable_count == 1
    assert evidence.page_count == 1


def test_live_execution_refuses_reader_without_verification_capability(tmp_path: Path) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)

    class ReaderWithoutVerify:
        def __init__(self, target: object) -> None:
            self._target = target

        def __getattr__(self, name: str) -> object:
            if name == "verify":
                raise AttributeError(name)
            return getattr(self._target, name)

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_artifact_verification_unavailable",
    ):
        resolver.resolve_live_source_execution(
            entry.entry_id,
            evidence,
            artifact_store=ReaderWithoutVerify(store),
        )


@pytest.mark.parametrize("error_type", [PermissionError, OSError])
def test_live_execution_does_not_hide_operational_verifier_denials(
    tmp_path: Path,
    error_type: type[OSError],
) -> None:
    from polisyos.runtime.http.resilience import guard_runtime_cas

    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    denial = error_type("verification capability lookup denied")

    class ReaderWithDeniedVerify:
        def __init__(self, target: object, error: OSError) -> None:
            self._target = target
            self._error = error

        def __getattr__(self, name: str) -> object:
            if name == "verify":
                raise self._error
            return getattr(self._target, name)

    guarded_store = guard_runtime_cas(ReaderWithDeniedVerify(store, denial))
    try:
        with pytest.raises(
            AcquisitionAuthorityError,
            match="live_source_execution_invalid",
        ) as exc_info:
            resolver.resolve_live_source_execution(
                entry.entry_id,
                evidence,
                artifact_store=guarded_store,
            )
        assert exc_info.value.__cause__ is denial
    finally:
        guarded_store.close()


def test_live_harness_receipt_resolves_exact_owner_bytes(tmp_path: Path) -> None:
    resolver, entry, _, evidence, family_receipt, _ = _live_execution_fixture(tmp_path)

    resolved = resolver.resolve_live_harness_receipt(
        entry.entry_id,
        evidence.authorization.attempt_id,
    )

    assert resolved.family_receipt == family_receipt
    assert resolved.receipt_owner_ref == ("repo://evidence/worldbank-wdi-live-harness.json")
    assert resolved.receipt_content_sha256 == _sha(
        resolver.repo_root / "evidence/worldbank-wdi-live-harness.json"
    )
    profile = SourceProfileRegistry.get_instance().get("worldbank_wdi")
    assert profile is not None
    assert resolved.connection_config_content_sha256 == content_sha256(
        resolve_connection_config(profile).to_dict(redact=True)
    )
    assert resolved.fetch_request_key == FetchRequest(dataset_id="GC.BAL.CASH.GD.ZS").request_key
    assert resolved.source_profile_family == "worldbank"


@pytest.mark.parametrize(
    ("carrier_updates", "error_code"),
    [
        (
            {"connection_config_content_sha256": "sha256:" + "0" * 64},
            "live_harness_connection_config_drift",
        ),
        (
            {"fetch_request_key": "sha256:" + "0" * 64},
            "live_harness_fetch_request_drift",
        ),
        (
            {"source_profile_family": "forged"},
            "live_harness_profile_family_drift",
        ),
    ],
)
def test_live_execution_recomputes_selected_harness_runtime_bindings(
    tmp_path: Path,
    carrier_updates: dict[str, object],
    error_code: str,
) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(
        tmp_path,
        carrier_updates=carrier_updates,
    )

    with pytest.raises(AcquisitionAuthorityError, match=error_code):
        resolver.resolve_live_source_execution(entry.entry_id, evidence, store)


def test_live_harness_receipt_rejects_file_drift(tmp_path: Path) -> None:
    resolver, entry, _, evidence, family_receipt, _ = _live_execution_fixture(tmp_path)
    path = resolver.repo_root / "evidence/worldbank-wdi-live-harness.json"
    path.write_text(
        json.dumps(
            {**family_receipt, "connector_class": "forged.ReplacementConnector"},
            sort_keys=True,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_harness_receipt_content_drift",
    ):
        resolver.resolve_live_harness_receipt(
            entry.entry_id,
            evidence.authorization.attempt_id,
        )


def test_live_harness_receipt_rejects_path_escape(tmp_path: Path) -> None:
    resolver, entry = _resolver(tmp_path)

    with pytest.raises(ValidationError, match="live harness receipt owner ref"):
        build_acquisition_authority_provision(
            baseline_owner_ref=resolver.provision.baseline_owner_ref,
            baseline_content_sha256=_sha(resolver.baseline_path),
            l5_measurement_registry_owner_ref=resolver.provision.l5_measurement_registry_owner_ref,
            l5_measurement_registry_content_sha256=_sha(resolver.l5_path),
            live_harness_receipts=(
                {
                    "entry_id": entry.entry_id,
                    "attempt_id": "n13b-worldbank-government-balance-001",
                    "receipt_owner_ref": "repo://../outside.json",
                    "receipt_content_sha256": "sha256:" + "0" * 64,
                },
            ),
        )


@pytest.mark.parametrize(
    ("entry_id", "attempt_id", "error_code"),
    [
        (
            "acquisition-authority:sha256:" + "0" * 64,
            "n13b-worldbank-government-balance-001",
            "authority_entry_unresolved",
        ),
        (
            _entry().entry_id,
            "n13b-worldbank-government-balance-999",
            "live_harness_receipt_provision_unresolved",
        ),
    ],
)
def test_live_harness_receipt_rejects_entry_or_attempt_mismatch(
    tmp_path: Path,
    entry_id: str,
    attempt_id: str,
    error_code: str,
) -> None:
    resolver, _, _, _, _, _ = _live_execution_fixture(tmp_path)

    with pytest.raises(
        AcquisitionAuthorityError,
        match=error_code,
    ):
        resolver.resolve_live_harness_receipt(entry_id, attempt_id)


def test_live_harness_receipt_rejects_reduced_shaped_green_payload(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    entry = _entry()
    attempt_id = "n13b-worldbank-government-balance-001"
    shaped_green: dict[str, object] = {
        "connector_id": "worldbank.wdi",
        "protocol_conformant": True,
        "harness_checks_passed": ["protocol_compliance"],
        "harness_check_failures": [],
        "safe_dry_run_passed": True,
        "simulator_intercepted": True,
        "network_escape_attempt_count": 0,
        "dry_run_attempts": [
            {
                "attempt_id": attempt_id,
                "profile_id": "worldbank_wdi",
                "request_dataset_id": "GC.BAL.CASH.GD.ZS",
                "outcome": "replay_fixture_missing_after_interception",
                "transport_intercepted": True,
            }
        ],
    }
    receipt_provision = _write_family_receipt(
        repo_root,
        entry_id=entry.entry_id,
        attempt_id=attempt_id,
        receipt=shaped_green,
    )
    resolver, _ = _resolver(
        repo_root,
        authority_entry=entry,
        live_harness_receipts=(receipt_provision,),
    )

    with pytest.raises(AcquisitionAuthorityError, match="live_harness_receipt_invalid"):
        resolver.resolve_live_harness_receipt(entry.entry_id, attempt_id)


@pytest.mark.parametrize(
    "missing_fields",
    [
        ("connection_config_content_sha256",),
        ("connection_config_content_sha256", "fetch_request_key"),
    ],
)
def test_live_harness_receipt_requires_selected_request_and_config_bindings(
    tmp_path: Path,
    missing_fields: tuple[str, ...],
) -> None:
    repo_root = tmp_path / "repo"
    entry = _entry()
    attempt_id = "n13b-worldbank-government-balance-001"
    family_receipt = _family_receipt(attempt_id)
    carrier = dict(family_receipt["dry_run_attempts"][0])
    for field in missing_fields:
        carrier.pop(field)
    family_receipt["dry_run_attempts"] = [carrier]
    receipt_provision = _write_family_receipt(
        repo_root,
        entry_id=entry.entry_id,
        attempt_id=attempt_id,
        receipt=family_receipt,
    )
    resolver, _ = _resolver(
        repo_root,
        authority_entry=entry,
        live_harness_receipts=(receipt_provision,),
    )

    with pytest.raises(AcquisitionAuthorityError, match="live_harness_receipt_invalid"):
        resolver.resolve_live_harness_receipt(entry.entry_id, attempt_id)


def test_live_harness_receipt_rejects_coordinated_owner_mutation(
    tmp_path: Path,
) -> None:
    resolver, entry, _, evidence, family_receipt, _ = _live_execution_fixture(tmp_path)
    mutated = {
        **family_receipt,
        "connector_class": "forged.ReplacementConnector",
    }
    receipt_provision = _write_family_receipt(
        resolver.repo_root,
        entry_id=entry.entry_id,
        attempt_id=evidence.authorization.attempt_id,
        receipt=mutated,
    )
    _write_provision(
        resolver.repo_root,
        baseline=resolver.baseline_path,
        l5_path=resolver.l5_path,
        baseline_owner_ref=resolver.provision.baseline_owner_ref,
        live_harness_receipts=(receipt_provision,),
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="acquisition_authority_provision_drift",
    ):
        resolver.resolve_live_harness_receipt(
            entry.entry_id,
            evidence.authorization.attempt_id,
        )


def test_live_passport_measures_normalized_snapshot_and_retains_raw_carrier(
    tmp_path: Path,
) -> None:
    resolver, _, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    boundary_candidate, prepared_epoch = _live_semantic_handshake(
        store, evidence, authority=resolver
    )

    passport = build_admission_passport(
        epoch_id=1,
        raw_evidence_ref=evidence.raw_evidence_ref,
        artifact_store=store,
        raw_artifact_id=str(evidence.raw_artifact_id),
        authority=resolver,
        boundary_candidate=boundary_candidate,
        prepared_epoch=prepared_epoch,
        live_source_execution=evidence,
    )

    assert passport.status is AdmissionStatus.ADMITTED
    assert passport.source_lane == "live_fetch"
    assert passport.live_source_execution == evidence
    assert passport.measured_profile.sample_row_count == 2
    assert {column.name for column in passport.measured_profile.columns} == {
        "country_code",
        "country_name",
        "decimal",
        "indicator_id",
        "indicator_name",
        "unit",
        "value",
        "year",
    }
    assert passport.measured_profile.sample_content_sha256 != evidence.raw_body_sha256
    assert passport.source_watermark == evidence.raw_body_sha256
    assert passport.raw_evidence_ref == evidence.raw_evidence_ref
    assert passport.source_authority_verified is True
    assert (
        revalidate_admission_passport(
            passport,
            artifact_store=store,
            authority=resolver,
        )
        == passport
    )


def test_live_overlay_derives_only_from_reopened_normalized_snapshot(
    tmp_path: Path,
) -> None:
    resolver, _, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    boundary_candidate, prepared_epoch = _live_semantic_handshake(
        store, evidence, authority=resolver
    )
    passport = build_admission_passport(
        epoch_id=1,
        raw_evidence_ref=evidence.raw_evidence_ref,
        artifact_store=store,
        raw_artifact_id=str(evidence.raw_artifact_id),
        authority=resolver,
        boundary_candidate=boundary_candidate,
        prepared_epoch=prepared_epoch,
        live_source_execution=evidence,
    )
    overlay = CatalogAcquisitionOverlay(
        resolver.baseline_path,
        tmp_path / "overlay.duckdb",
    )
    overlay.initialize()

    receipt = overlay.admit_epoch(
        passport=passport,
        prepared_epoch=prepared_epoch,
        boundary_candidate=boundary_candidate,
        artifact_store=store,
        authority=resolver,
    )

    assert receipt.admitted_observation_count == 2
    con = duckdb.connect(str(overlay.overlay_path), read_only=True)
    try:
        assert con.execute("SELECT value FROM ds_observations ORDER BY year").fetchall() == [
            (-18.2,),
            (-17.1,),
        ]
    finally:
        con.close()
        overlay.close()


def test_live_overlay_rejects_mutated_execution_receipt(tmp_path: Path) -> None:
    resolver, _, store, evidence, receipt, _ = _live_execution_fixture(tmp_path)
    boundary_candidate, prepared_epoch = _live_semantic_handshake(
        store, evidence, authority=resolver
    )
    passport = build_admission_passport(
        epoch_id=1,
        raw_evidence_ref=evidence.raw_evidence_ref,
        artifact_store=store,
        raw_artifact_id=str(evidence.raw_artifact_id),
        authority=resolver,
        boundary_candidate=boundary_candidate,
        prepared_epoch=prepared_epoch,
        live_source_execution=evidence,
    )
    mutated = evidence.model_copy(
        update={
            "family_receipt": {**receipt, "safe_dry_run_passed": False},
        }
    )
    forged = passport.model_copy(update={"live_source_execution": mutated})
    overlay = CatalogAcquisitionOverlay(
        resolver.baseline_path,
        tmp_path / "overlay.duckdb",
    )
    overlay.initialize()

    with pytest.raises(OverlayAdmissionError, match="live_source_execution_unresolved"):
        overlay.admit_epoch(
            passport=forged,
            prepared_epoch=prepared_epoch,
            boundary_candidate=boundary_candidate,
            artifact_store=store,
            authority=resolver,
        )
    overlay.close()


def _rebuild_live_evidence(
    evidence: LiveSourceExecutionEvidence,
    **updates: object,
) -> LiveSourceExecutionEvidence:
    values: dict[str, object] = {
        "authorization": evidence.authorization,
        "family_receipt": evidence.family_receipt,
        "request_ref": evidence.request_ref,
        "raw_evidence_ref": evidence.raw_evidence_ref,
        "transport_trace": evidence.transport_trace,
        "raw_artifact_id": evidence.raw_artifact_id,
        "raw_artifact_ref": evidence.raw_artifact_ref,
        "evidence_bundle_ref": evidence.evidence_bundle_ref,
        "data_snapshot_ref": evidence.data_snapshot_ref,
        "normalized_data_artifact_id": evidence.normalized_data_artifact_id,
        "variable_count": evidence.variable_count,
        "page_count": evidence.page_count,
        "baseline_before_sha256": evidence.baseline_before_sha256,
        "baseline_after_sha256": evidence.baseline_after_sha256,
        "raw_body_sha256": evidence.raw_body_sha256,
        "normalized_result_content_sha256": (evidence.normalized_result_content_sha256),
    }
    values.update(updates)
    return build_live_source_execution_evidence(**values)  # type: ignore[arg-type]


def _rebind_live_request_and_transport(
    tmp_path: Path,
    evidence: LiveSourceExecutionEvidence,
    family_receipt: dict[str, object],
    *,
    mutation: str,
) -> LiveSourceExecutionEvidence:
    request_event = resolve_linked_request_event(evidence.raw_evidence_ref)
    request = dict(request_event["request"])
    url = "https://api.worldbank.org/v2/country/UKR/indicator/GC.BAL.CASH.GD.ZS"
    params = {
        "date": "2023:2024",
        "format": "json",
        "page": "1",
        "per_page": "1000",
    }
    if mutation == "request_variables":
        request["request_variables"] = ["FP.CPI.TOTL"]
    elif mutation == "country":
        request["filters"] = {"country": ["POL"]}
        url = url.replace("/UKR/", "/POL/")
    elif mutation == "date":
        request["date_start"] = "2019-01-01"
        params["date"] = "2019:2024"
    elif mutation == "page_size":
        request["page_size"] = 0
        params["per_page"] = "0"
    elif mutation == "url":
        url = url.replace("api.worldbank.org", "attacker.invalid")
    elif mutation == "params":
        params["date"] = "2022:2024"
    else:  # pragma: no cover - test helper contract
        raise AssertionError(mutation)

    profile = SourceProfileRegistry.get_instance().get("worldbank_wdi")
    assert profile is not None
    authorization = build_live_execution_authorization(
        attempt_id=evidence.authorization.attempt_id,
        connector_id=evidence.authorization.connector_id,
        request_dataset_id=evidence.authorization.request_variables[0],
        request=request,
        schema_contract=request["schema_contract"],
        source_profile=profile,
        baseline_sha256=evidence.baseline_before_sha256,
        family_receipt=family_receipt,
        max_response_bytes=evidence.authorization.budget.max_response_bytes,
        max_decompressed_bytes=evidence.authorization.budget.max_decompressed_bytes,
    )
    journal = AppendOnlyEvidenceJournal(tmp_path / f"mutated-{mutation}.jsonl")
    request_ref = journal.append_request(
        attempt_id=authorization.attempt_id,
        request=request,
    )
    transport_ref = journal.append_transport_attempt(
        attempt_id=authorization.attempt_id,
        request_ref=request_ref,
        connector_id=authorization.connector_id,
        url=url,
        params=params,
    )
    raw_body = resolve_raw_response_body(evidence.raw_evidence_ref)
    journal.append_heartbeat(
        attempt_id=authorization.attempt_id,
        phase="attempt_started",
        progress_bytes=0,
        elapsed_seconds=0.0,
    )
    journal.append_heartbeat(
        attempt_id=authorization.attempt_id,
        phase="response_headers",
        progress_bytes=0,
        elapsed_seconds=0.1,
    )
    journal.append_heartbeat(
        attempt_id=authorization.attempt_id,
        phase="body_progress",
        progress_bytes=len(raw_body),
        elapsed_seconds=0.2,
    )
    raw_ref = journal.append_raw_evidence(
        attempt_id=authorization.attempt_id,
        request_ref=request_ref,
        transport_ref=transport_ref,
        payload=raw_body,
        status_code=200,
        response_headers={"content-type": "application/json"},
        budget=authorization.budget,
    )
    return _rebuild_live_evidence(
        evidence,
        authorization=authorization,
        request_ref=request_ref,
        raw_evidence_ref=raw_ref,
        transport_trace=resolve_live_transport_trace(raw_ref),
    )


def _rebind_normalized_result(
    store: FileSystemCAS,
    evidence: LiveSourceExecutionEvidence,
    result: FetchResult,
    *,
    field_name: str,
) -> LiveSourceExecutionEvidence:
    frame = result.data.copy()
    replacements = {
        "value": -999.0,
        "unit": "percentage points",
        "decimal": 7,
        "indicator_name": "Fabricated government balance",
    }
    frame.loc[0, field_name] = replacements[field_name]
    mutated_result = result.model_copy(update={"data": frame})
    serialized, media_type = ResultSerializer.serialize(mutated_result)
    data_ref = store.put_bytes(
        serialized,
        ArtifactWriteOptions(
            kind="fabric.connector_cache.payload",
            media_type=media_type,
        ),
    )
    evidence_bundle_ref = persist_evidence_bundle(
        store,
        build_evidence_bundle(
            sources=[data_ref],
            notes=["adversarial normalized projection"],
        ),
    )
    snapshot = DataSnapshot(
        data_ref=data_ref,
        evidence_ref=evidence_bundle_ref,
        stats={"datasets_fetched": 1, "source": "orchestrated_ingestion:test"},
        notes=["fabric.data_plane.orchestrator", "datasets=1"],
    )
    snapshot_artifact = store.put_json(
        snapshot,
        ArtifactWriteOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return _rebuild_live_evidence(
        evidence,
        evidence_bundle_ref=evidence_bundle_ref,
        data_snapshot_ref=DataSnapshotRef(artifact_id=snapshot_artifact.artifact_id),
        normalized_data_artifact_id=data_ref.artifact_id,
    )


def test_live_execution_rejects_mutated_family_receipt(tmp_path: Path) -> None:
    resolver, entry, store, evidence, receipt, _ = _live_execution_fixture(tmp_path)
    mutated_receipt = {**receipt, "safe_dry_run_passed": False}
    mutated = evidence.model_copy(update={"family_receipt": mutated_receipt})

    with pytest.raises(AcquisitionAuthorityError, match="live_source_execution_invalid"):
        resolver.resolve_live_source_execution(entry.entry_id, mutated, store)


def test_live_execution_rejects_caller_fabricated_shaped_green_receipt(
    tmp_path: Path,
) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    request_event = resolve_linked_request_event(evidence.raw_evidence_ref)
    request = dict(request_event["request"])
    shaped_green = {
        "connector_id": "worldbank.wdi",
        "protocol_conformant": True,
        "harness_checks_passed": ["protocol_compliance"],
        "harness_check_failures": [],
        "safe_dry_run_passed": True,
        "simulator_intercepted": True,
        "network_escape_attempt_count": 0,
        "dry_run_attempts": [
            {
                "attempt_id": evidence.authorization.attempt_id,
                "profile_id": "worldbank_wdi",
                "request_dataset_id": "GC.BAL.CASH.GD.ZS",
                "outcome": "replay_fixture_missing_after_interception",
                "transport_intercepted": True,
            }
        ],
    }
    profile = SourceProfileRegistry.get_instance().get("worldbank_wdi")
    assert profile is not None
    forged_authorization = build_live_execution_authorization(
        attempt_id=evidence.authorization.attempt_id,
        connector_id=evidence.authorization.connector_id,
        request_dataset_id=evidence.authorization.request_variables[0],
        request=request,
        schema_contract=entry.schema_projection(),
        source_profile=profile,
        baseline_sha256=evidence.baseline_before_sha256,
        family_receipt=shaped_green,
        max_response_bytes=evidence.authorization.budget.max_response_bytes,
        max_decompressed_bytes=evidence.authorization.budget.max_decompressed_bytes,
    )
    forged = _rebuild_live_evidence(
        evidence,
        authorization=forged_authorization,
        family_receipt=shaped_green,
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_harness_receipt_evidence_drift",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, forged, store)


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        ("request_variables", "live_request_owner_projection_drift"),
        ("country", "live_request_scope_invalid"),
        ("date", "live_request_scope_invalid"),
        ("page_size", "live_request_scope_invalid"),
        ("url", "live_transport_owner_projection_drift"),
        ("params", "live_transport_owner_projection_drift"),
    ],
)
def test_live_execution_authority_rederives_request_and_transport_scope(
    tmp_path: Path,
    mutation: str,
    error_code: str,
) -> None:
    resolver, entry, store, evidence, family_receipt, _ = _live_execution_fixture(tmp_path)
    forged = _rebind_live_request_and_transport(
        tmp_path,
        evidence,
        family_receipt,
        mutation=mutation,
    )

    with pytest.raises(AcquisitionAuthorityError, match=error_code):
        resolver.resolve_live_source_execution(entry.entry_id, forged, store)


@pytest.mark.parametrize(
    "field_name",
    ["value", "unit", "decimal", "indicator_name"],
)
def test_live_execution_authority_rederives_all_normalized_fields_from_raw(
    tmp_path: Path,
    field_name: str,
) -> None:
    resolver, entry, store, evidence, _, result = _live_execution_fixture(tmp_path)
    forged = _rebind_normalized_result(
        store,
        evidence,
        result,
        field_name=field_name,
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_normalized_raw_projection_drift",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, forged, store)


def test_live_passport_rejects_source_watermark_not_bound_to_raw_body(
    tmp_path: Path,
) -> None:
    resolver, _, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    boundary_candidate, prepared_epoch = _live_semantic_handshake(
        store, evidence, authority=resolver
    )
    passport = build_admission_passport(
        epoch_id=1,
        raw_evidence_ref=evidence.raw_evidence_ref,
        artifact_store=store,
        raw_artifact_id=str(evidence.raw_artifact_id),
        authority=resolver,
        boundary_candidate=boundary_candidate,
        prepared_epoch=prepared_epoch,
        live_source_execution=evidence,
    )
    forged = passport.model_copy(update={"source_watermark": "sha256:" + "0" * 64})

    with pytest.raises(ValueError, match="source_watermark_content_drift"):
        revalidate_admission_passport(
            forged,
            artifact_store=store,
            authority=resolver,
        )


def test_live_execution_rejects_recomputed_wrong_raw_cas(tmp_path: Path) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    fabricated = store.put_bytes(
        b'{"fabricated":true}',
        ArtifactWriteOptions(
            kind="fabric.acquisition.raw_evidence",
            media_type="application/json",
        ),
        return_selected_profile=True,
    )
    mutated = _rebuild_live_evidence(
        evidence,
        raw_artifact_id=fabricated.artifact_id,
        raw_artifact_ref=fabricated,
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_raw_journal_cas_mismatch",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, mutated, store)


def test_live_execution_rejects_wrong_snapshot_ref(tmp_path: Path) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    mutated = _rebuild_live_evidence(
        evidence,
        data_snapshot_ref=DataSnapshotRef(artifact_id=evidence.evidence_bundle_ref.artifact_id),
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_artifact_ref_manifest_drift",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, mutated, store)


def test_live_execution_recomputes_one_dataset_from_snapshot(tmp_path: Path) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    snapshot = DataSnapshot.model_validate(
        from_canonical_bytes(store.get_bytes(evidence.data_snapshot_ref.artifact_id))
    )
    expanded = snapshot.model_copy(update={"stats": {**snapshot.stats, "datasets_fetched": 2}})
    expanded_ref = store.put_json(
        expanded,
        ArtifactWriteOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    mutated = _rebuild_live_evidence(
        evidence,
        data_snapshot_ref=DataSnapshotRef(artifact_id=expanded_ref.artifact_id),
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_snapshot_dataset_count_invalid",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, mutated, store)


def test_live_execution_recomputes_one_call_from_complete_journal(
    tmp_path: Path,
) -> None:
    resolver, entry, store, evidence, _, _ = _live_execution_fixture(tmp_path)
    retry_request = {
        "variable_id": "government.balance",
        "schema_contract": {"columns": ["value"]},
    }
    retry_request_ref = append_fsync_jsonl(
        Path(evidence.request_ref.journal_path),
        {
            "sequence": evidence.raw_evidence_ref.sequence + 1,
            "event_kind": "request",
            "attempt_id": "renamed-retry",
            "request": retry_request,
            "request_sha256": content_sha256(retry_request),
        },
    )
    append_fsync_jsonl(
        Path(evidence.request_ref.journal_path),
        {
            "sequence": retry_request_ref.sequence + 1,
            "event_kind": "transport_attempt",
            "attempt_id": "renamed-retry",
            "transport_attempt": {
                "request_event_sha256": retry_request_ref.event_sha256,
                "connector_id": "worldbank.wdi",
                "url": ("https://api.worldbank.org/v2/country/UKR/indicator/GC.BAL.CASH.GD.ZS"),
                "params": {"page": "1"},
                "params_sha256": content_sha256({"page": "1"}),
            },
        },
    )

    result = resolver.resolve_live_source_execution(entry.entry_id, evidence, store)

    assert result.data is not None


def test_live_execution_recomputes_one_page_from_fetch_result(tmp_path: Path) -> None:
    resolver, entry, store, evidence, _, expected = _live_execution_fixture(tmp_path)
    paged = expected.model_copy(update={"has_more": True, "next_page_token": "page-2"})
    serialized, media_type = ResultSerializer.serialize(paged)
    data_ref = store.put_bytes(
        serialized,
        ArtifactWriteOptions(
            kind="fabric.connector_cache.payload",
            media_type=media_type,
        ),
    )
    evidence_bundle_ref = persist_evidence_bundle(
        store,
        build_evidence_bundle(sources=[data_ref], notes=["two-page adversarial fixture"]),
    )
    snapshot = DataSnapshot(
        data_ref=data_ref,
        evidence_ref=evidence_bundle_ref,
        stats={"datasets_fetched": 1, "source": "orchestrated_ingestion:test"},
        notes=["fabric.data_plane.orchestrator", "datasets=1"],
    )
    snapshot_artifact = store.put_json(
        snapshot,
        ArtifactWriteOptions(
            kind="fabric.data_snapshot",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.core.DataSnapshot", version="0.2.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    mutated = _rebuild_live_evidence(
        evidence,
        evidence_bundle_ref=evidence_bundle_ref,
        data_snapshot_ref=DataSnapshotRef(artifact_id=snapshot_artifact.artifact_id),
        normalized_data_artifact_id=data_ref.artifact_id,
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_result_not_one_page",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, mutated, store)


def test_live_execution_recomputes_one_variable_from_request(tmp_path: Path) -> None:
    resolver, entry, store, evidence, receipt, _ = _live_execution_fixture(tmp_path)
    original_event = resolve_linked_request_event(evidence.raw_evidence_ref)
    request = dict(original_event["request"])
    request["variable_id"] = "government.unrequested_sibling"
    profile = SourceProfileRegistry.get_instance().get("worldbank_wdi")
    assert profile is not None
    authorization = build_live_execution_authorization(
        attempt_id=evidence.authorization.attempt_id,
        connector_id=evidence.authorization.connector_id,
        request_dataset_id=evidence.authorization.request_variables[0],
        request=request,
        schema_contract=entry.schema_projection(),
        source_profile=profile,
        baseline_sha256=evidence.baseline_before_sha256,
        family_receipt=receipt,
        max_response_bytes=evidence.authorization.budget.max_response_bytes,
        max_decompressed_bytes=(evidence.authorization.budget.max_decompressed_bytes),
    )
    journal = AppendOnlyEvidenceJournal(tmp_path / "wrong-variable-journal.jsonl")
    request_ref = journal.append_request(
        attempt_id=authorization.attempt_id,
        request=request,
    )
    transport_ref = journal.append_transport_attempt(
        attempt_id=authorization.attempt_id,
        request_ref=request_ref,
        connector_id="worldbank.wdi",
        url=("https://api.worldbank.org/v2/country/UKR/indicator/GC.BAL.CASH.GD.ZS"),
        params={"format": "json", "page": "1", "per_page": "1000"},
    )
    raw_body = resolve_raw_response_body(evidence.raw_evidence_ref)
    journal.append_heartbeat(
        attempt_id=authorization.attempt_id,
        phase="attempt_started",
        progress_bytes=0,
        elapsed_seconds=0.0,
    )
    journal.append_heartbeat(
        attempt_id=authorization.attempt_id,
        phase="response_headers",
        progress_bytes=0,
        elapsed_seconds=0.1,
    )
    journal.append_heartbeat(
        attempt_id=authorization.attempt_id,
        phase="body_progress",
        progress_bytes=len(raw_body),
        elapsed_seconds=0.2,
    )
    raw_ref = journal.append_raw_evidence(
        attempt_id=authorization.attempt_id,
        request_ref=request_ref,
        transport_ref=transport_ref,
        payload=raw_body,
        status_code=200,
        response_headers={"content-type": "application/json"},
        budget=authorization.budget,
    )
    mutated = _rebuild_live_evidence(
        evidence,
        authorization=authorization,
        request_ref=request_ref,
        raw_evidence_ref=raw_ref,
        transport_trace=resolve_live_transport_trace(raw_ref),
    )

    with pytest.raises(
        AcquisitionAuthorityError,
        match="live_request_owner_projection_drift",
    ):
        resolver.resolve_live_source_execution(entry.entry_id, mutated, store)


def test_authority_rejects_catalog_license_and_owner_byte_drift(tmp_path: Path) -> None:
    restricted, entry = _resolver(tmp_path / "restricted", license_id="all-rights-reserved")
    with pytest.raises(AcquisitionAuthorityError, match="license_not_admissible"):
        restricted.resolve(entry.entry_id)

    resolver, entry = _resolver(tmp_path / "l5-drift")
    resolver.l5_path.write_text("{}", encoding="utf-8")
    with pytest.raises(
        AcquisitionAuthorityError,
        match="provision_l5_identity_drift",
    ):
        resolver.resolve(entry.entry_id)


def test_authority_rejects_self_authored_and_invented_exact_edges() -> None:
    values = _entry().model_dump(mode="python", exclude={"entry_id"})
    values["schema_columns"] = tuple(
        AuthoritySchemaColumn.model_validate(column) for column in values["schema_columns"]
    )
    values["evidence_refs"] = ("self://invented",)
    with pytest.raises(ValidationError, match="cannot be self-authored"):
        build_authority_entry(**values)

    values = _entry().model_dump(mode="python", exclude={"entry_id"})
    values["schema_columns"] = tuple(
        AuthoritySchemaColumn.model_validate(column) for column in values["schema_columns"]
    )
    values.update(
        {
            "alignment_method": "exact",
            "alignment_confidence": 0.0,
        }
    )
    with pytest.raises(ValidationError, match="exact authority alignment"):
        build_authority_entry(**values)

    values = _entry().model_dump(mode="python", exclude={"entry_id"})
    values["schema_columns"] = tuple(
        AuthoritySchemaColumn.model_validate(column) for column in values["schema_columns"]
    )
    values["local_source_path"] = "evidence/should-not-travel.json"
    with pytest.raises(ValidationError, match="cannot carry local authority fields"):
        build_authority_entry(**values)


def test_authority_rejects_landing_identifier_collision_with_epoch_zero(
    tmp_path: Path,
) -> None:
    values = _entry().model_dump(mode="python", exclude={"entry_id"})
    values["schema_columns"] = tuple(
        AuthoritySchemaColumn.model_validate(column) for column in values["schema_columns"]
    )
    values["landing_dataset_id"] = "source-worldbank-balance"
    collision = build_authority_entry(**values)
    resolver, entry = _resolver(tmp_path, authority_entry=collision)

    with pytest.raises(
        AcquisitionAuthorityError,
        match="landing_identifier_collides_with_epoch_zero",
    ):
        resolver.resolve(entry.entry_id)
