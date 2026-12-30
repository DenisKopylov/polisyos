"""Real-owner free-growth proof for the generic capability-discovery UI."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx
import pytest
import uvicorn
from _helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

from polisyos.core.contracts.capability_discovery import CapabilityDiscoveryRequest
from polisyos.core.contracts.runtime import ApiMeta
from polisyos.core.contracts.search import SearchRequest
from polisyos.runtime.http.container import RuntimeContainerOverrides
from polisyos.runtime.http.execution_policy import RuntimeExecutionPolicyResolver
from polisyos.runtime.http.services.control_registry_providers import (
    resolve_control_registry_providers,
)
from polisyos.runtime.quality.capability_authority import (
    CapabilityDiscoveryAuthorityResolver,
)
from polisyos.runtime.quality.capability_discovery import (
    CapabilityDiscoveryComposer,
    LexCandidateCapabilityDiscoveryProvider,
    load_capability_index_release,
)
from polisyos.runtime.quality.capability_index_compiler import (
    CapabilityIndexCompilerConfig,
    _create_fixture_lex_kg,
    build_capability_discovery_snapshot,
    compile_capability_index,
    deterministic_capability_id,
)
from polisyos.runtime.quality.capability_resolver import CapabilityExecutionResolver

SLICE_BASE = "c31c8cec725727637ee986e4541ac7926a553513"
OPENING_DASHBOARD_PATH_COUNT = 1_087
FRONTEND_VITEST_IDENTITY = (
    "src/features/evidence/components/CapabilityDiscoveryPanel.free-growth.test.tsx"
)
LEX_TABLES = (
    "lex_rule_thresholds",
    "lex_normative_facts",
    "lex_temporal_audit",
    "lex_references",
    "lex_entities",
    "lex_amendments",
)
LEX_REQUIRED_COLUMNS = {
    "lex_rule_thresholds": frozenset(
        {
            "threshold_id",
            "fact_id",
            "metric",
            "operator",
            "value_decimal",
            "value_text",
            "unit",
            "applies_to",
        }
    ),
    "lex_normative_facts": frozenset(
        {
            "fact_id",
            "subject_id",
            "doc_id",
            "fused_confidence",
            "grounding_status",
            "canonical_status",
            "reference_resolution_status",
            "effective_from",
            "effective_to",
            "temporal_state",
            "temporal_resolution_status",
            "jurisdiction",
            "hallucination_flags_json",
            "provision_citation",
            "extraction_source",
        }
    ),
    "lex_temporal_audit": frozenset({"fact_id", "audit_id"}),
    "lex_references": frozenset({"doc_id", "reference_id"}),
    "lex_entities": frozenset({"entity_id"}),
    "lex_amendments": frozenset({"amendment_id", "amended_doc_id"}),
}


def _product_root() -> Path:
    """Resolve the same product under the stand launcher and plain local pytest."""
    selected = os.environ.get("POLISYOS_PROTOTYPE_PRODUCT_ROOT")
    return Path(selected).resolve() if selected else Path(__file__).resolve().parents[3]


def test_new_legal_norm_owner_row_appears_without_frontend_code_change(
    tmp_path: Path,
) -> None:
    """Grow through Lex/CapabilityIndex and render without a frontend byte edit."""
    product_root = _product_root()
    repository_root = Path(_git(product_root, "rev-parse", "--show-toplevel").strip())
    repository_prefix = _git(product_root, "rev-parse", "--show-prefix").strip()
    assert repository_prefix == "policy-engine/"

    opening_paths = tuple(
        line
        for line in _git(
            repository_root,
            "ls-tree",
            "-r",
            "--name-only",
            SLICE_BASE,
            "--",
            "policy-engine/apps/runtime-dashboard/src",
        ).splitlines()
        if line
    )
    assert len(opening_paths) == OPENING_DASHBOARD_PATH_COUNT
    assert "policy-engine/apps/runtime-dashboard/src/App.tsx" in opening_paths

    frontend_before = _source_snapshot(
        repository_root,
        "policy-engine/apps/runtime-dashboard/src",
    )
    backend_before = _source_snapshot(repository_root, "policy-engine/src")

    nonce = uuid.uuid4().hex
    metric = f"ds10_growth_{nonce}"
    threshold_id = f"threshold:ds10:{nonce}"
    owner_construct = f"{metric}_subject_{nonce}"
    generated_ref = deterministic_capability_id(
        owner_construct,
        "lex_norm",
        threshold_id,
        metric,
    )
    generated_bytes = generated_ref.encode("utf-8")
    assert all(generated_bytes not in payload for payload in frontend_before.bytes_by_path.values())
    assert all(generated_bytes not in payload for payload in backend_before.bytes_by_path.values())

    owner_root = tmp_path / "owner_data"
    lex_path = (
        owner_root
        / "lex"
        / "lex-amendment-only-optimized-20260501-v3"
        / "finalize"
        / "lex_knowledge_graph.duckdb"
    )
    _create_fixture_lex_kg(owner_root)
    with duckdb.connect(str(lex_path)) as connection:
        for table in LEX_TABLES:
            connection.execute(f"DELETE FROM {table}")  # noqa: S608 -- names come from LEX_TABLES.
        _insert_legal_norm(
            connection,
            nonce=nonce,
            metric=metric,
            threshold_id=threshold_id,
            canonical_status="canonicalized",
        )
        _insert_legal_norm(
            connection,
            nonce=f"rejected_{nonce}",
            metric=f"unrelated_{nonce}",
            threshold_id=f"threshold:rejected:{nonce}",
            canonical_status="canonicalized",
        )
        _insert_legal_norm(
            connection,
            nonce=f"quarantined_{nonce}",
            metric=f"quarantined_{nonce}",
            threshold_id=f"threshold:quarantined:{nonce}",
            canonical_status="quarantined",
        )
        _insert_legal_norm(
            connection,
            nonce=f"malformed_{nonce}",
            metric=f"malformed_{nonce}",
            threshold_id=f"threshold:malformed:{nonce}",
            canonical_status="canonicalized",
            hallucination_flags="not-json",
        )
        _insert_legal_norm(
            connection,
            nonce=f"ambiguous_{nonce}",
            metric=f"ambiguous_{nonce}",
            threshold_id=f"threshold:ambiguous:{nonce}",
            canonical_status="canonicalized",
        )
        connection.execute(
            "INSERT INTO lex_normative_facts SELECT * FROM lex_normative_facts WHERE fact_id = ?",
            [f"fact:ds10:ambiguous_{nonce}"],
        )
        _insert_legal_norm(
            connection,
            nonce=f"stale_{nonce}",
            metric=f"stale_{nonce}",
            threshold_id=f"threshold:stale:{nonce}",
            canonical_status="canonicalized",
            effective_to="2026-01-01",
        )
        connection.execute(
            """
            INSERT INTO lex_rule_thresholds (
                threshold_id, fact_id, metric, operator, value_decimal, value_text,
                unit, applies_to, metadata, created_at
            ) VALUES (?, ?, ?, '<=', '1', '1', 'unit', ?, '{}', current_timestamp)
            """,
            [
                f"threshold:missing:{nonce}",
                f"fact:missing:{nonce}",
                f"missing_{nonce}",
                nonce,
            ],
        )
        connection.execute(
            """
            INSERT INTO lex_rule_thresholds (
                threshold_id, fact_id, metric, operator, value_decimal, value_text,
                unit, applies_to, metadata, created_at
            ) VALUES (?, ?, ?, '<=', '1', '1', 'unit', ?, '{}', current_timestamp)
            """,
            [
                f"threshold:zz-limit:{nonce}",
                f"fact:limit:{nonce}",
                f"limit_{nonce}",
                nonce,
            ],
        )

    build = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=owner_root,
            output_dir=tmp_path / "capability_index",
            mode="fixture",
            generated_at="2026-08-26T09:00:00+03:00",
            max_lex_capabilities=7,
        )
    )
    assert build.capability_index is not None
    candidate_snapshot = build.capability_index.metadata["legal_norm_candidate_index_snapshot"]
    assert candidate_snapshot["source_candidate_count"] == 8
    assert candidate_snapshot["selected_candidate_count"] == 2
    records_by_threshold = {
        record["threshold_id"]: record for record in candidate_snapshot["records"]
    }
    assert len(records_by_threshold) == 7
    assert "threshold:zz-limit:" + nonce not in records_by_threshold
    assert records_by_threshold[threshold_id]["selection_disposition"] == "eligible"
    assert records_by_threshold[f"threshold:quarantined:{nonce}"]["selection_reasons"] == [
        "source_canonical_status_not_admitted"
    ]
    assert (
        records_by_threshold[f"threshold:malformed:{nonce}"]["source_hallucination_flags_status"]
        == "malformed"
    )
    assert (
        "source_hallucination_flags_malformed"
        in records_by_threshold[f"threshold:malformed:{nonce}"]["selection_reasons"]
    )
    assert records_by_threshold[f"threshold:stale:{nonce}"]["selection_reasons"] == [
        "source_temporal_interval_expired"
    ]
    assert records_by_threshold[f"threshold:missing:{nonce}"]["fact_binding_status"] == (
        "fact_missing"
    )
    ambiguous = records_by_threshold[f"threshold:ambiguous:{nonce}"]
    assert ambiguous["fact_binding_status"] == "fact_ambiguous"
    assert len(ambiguous["source_fact_refs"]) == 2
    assert candidate_snapshot["completeness"] == "incomplete"
    assert candidate_snapshot["incompleteness_reasons"] == ["legal_candidate_budget_cutoff"]

    complete_build = compile_capability_index(
        CapabilityIndexCompilerConfig(
            production_data_root=owner_root,
            output_dir=tmp_path / "capability_index_complete",
            mode="fixture",
            generated_at="2026-08-26T09:00:00+03:00",
            max_lex_capabilities=8,
        )
    )
    assert complete_build.capability_index is not None
    complete_snapshot = complete_build.capability_index.metadata[
        "legal_norm_candidate_index_snapshot"
    ]
    assert complete_snapshot["source_candidate_count"] == 8
    assert complete_snapshot["selected_candidate_count"] == 2
    assert complete_snapshot["completeness"] == "complete"
    complete_index = load_capability_index_release(complete_build.primary_duckdb_path)
    complete_candidate_provider = LexCandidateCapabilityDiscoveryProvider(
        capability_index_loader=lambda: complete_index
    )
    complete_request = CapabilityDiscoveryRequest(
        search=SearchRequest(
            request_id="search:ds10-free-growth-complete",
            query_text=generated_ref,
            construct_refs=(generated_ref,),
            intent="capability_discovery",
            required_layers=("L3",),
            authority_purpose="review_capability_candidates",
            allowed_modes=("exact", "lexical"),
            budget={"top_k": 1},
            rule_version="policyos.ds10.discovery.v1",
        ),
        resource_kinds=("legal_norm",),
        audience="REVIEWER",
    )
    complete_composer = CapabilityDiscoveryComposer(
        providers=(complete_candidate_provider,),
        execution_resolver=CapabilityExecutionResolver(
            operation_registry=None,
            conformance_verifier=None,
            policy_resolver=RuntimeExecutionPolicyResolver(
                default_profile="dev",
                worker_backend="embedded",
                state_store_backend="sqlite",
                sqlite_path=":memory:",
                postgres_dsn=None,
            ),
        ),
        authority_resolver=CapabilityDiscoveryAuthorityResolver(production_approval_resolver=None),
        observed_at=lambda: datetime(2026, 8, 26, 6, 0, tzinfo=UTC),
    )
    complete_response = complete_composer.search(
        complete_request, meta=ApiMeta(request_id="http:ds10-free-growth-complete")
    )
    assert len(complete_response.results) == 1
    assert complete_response.results[0].capability_ref == generated_ref
    assert complete_response.results[0].discovery_result.state == "discoverable"
    assert complete_response.results[0].execution_result.state == "not_established"
    assert complete_response.results[0].authority_result.state == "bridge_missing"
    assert complete_response.results[0].authoritative_for == ()

    owner_rows = build_capability_discovery_snapshot(build.capability_index)
    owner_refs = {row.capability_ref for row in owner_rows}
    assert generated_ref in owner_refs
    assert len(owner_rows) == 2
    assert not any("quarantined" in ref or "malformed" in ref for ref in owner_refs)

    loaded_index = load_capability_index_release(build.primary_duckdb_path)
    assert loaded_index.metadata["legal_norm_candidate_index_snapshot"] == candidate_snapshot
    provider = LexCandidateCapabilityDiscoveryProvider(capability_index_loader=lambda: loaded_index)
    registry = _EmptyRegistry()
    registry_providers = resolve_control_registry_providers(
        connectors_factory=lambda: registry,
        source_profiles_factory=lambda: registry,
        binding_profiles_factory=lambda: registry,
        model_profiles_factory=lambda: registry,
        capability_discovery_providers=(provider,),
    )
    runtime_env = build_runtime_api_env(
        tmp_path / "runtime",
        include_test_client=False,
        app_kwargs={
            "container_overrides": RuntimeContainerOverrides(
                control_registry_providers=registry_providers
            )
        },
    )
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            runtime_env["app"],
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="on",
        )
    )
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, name="ds10-real-runtime", daemon=True)
    thread.start()
    try:
        _wait_until_started(server, thread)
        base_url = f"http://127.0.0.1:{port}"
        response_bytes = _post_search(base_url, generated_ref)
        packet = json.loads(response_bytes)
        assert [item["capability_ref"] for item in packet["results"]] == [generated_ref]
        item = packet["results"][0]
        assert item["discovery_result"]["state"] == "recall_unmeasured"
        assert "legal_candidate_budget_cutoff" in item["discovery_result"]["reason_codes"]
        assert item["execution_result"]["state"] == "not_established"
        assert item["authority_result"]["state"] != "admitted_authority"
        assert "not_established" in item["authority_result"]["reason_codes"]
        assert packet["frontier"]["candidates"][0]["candidate_ref"] == generated_ref
        assert packet["frontier"]["rejected_candidates"]
        limited_packet = json.loads(_post_search(base_url, generated_ref, top_k=0))
        assert limited_packet["results"] == []
        assert limited_packet["frontier"]["completeness_status"] == "recall_unmeasured"
        assert (
            "legal_candidate_budget_cutoff" in limited_packet["frontier"]["incompleteness_reasons"]
        )
        assert (
            "lex_candidate_search_budget_cutoff"
            in limited_packet["frontier"]["incompleteness_reasons"]
        )

        frontend_env = {
            **os.environ,
            "VITE_RUNTIME_API_URL": base_url,
            "DS10_CAPABILITY_BASE_URL": base_url,
            "DS10_CAPABILITY_GENERATED_ID": generated_ref,
        }
        completed = subprocess.run(
            [
                "corepack",
                "pnpm",
                "--filter",
                "@polisyos/runtime-dashboard",
                "exec",
                "vitest",
                "run",
                FRONTEND_VITEST_IDENTITY,
            ],
            cwd=product_root,
            env=frontend_env,
            check=False,
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
    finally:
        server.should_exit = True
        thread.join(timeout=30)
        close_runtime_api_env(runtime_env)

    frontend_after = _source_snapshot(
        repository_root,
        "policy-engine/apps/runtime-dashboard/src",
    )
    assert frontend_after.paths == frontend_before.paths
    assert frontend_after.partition == frontend_before.partition
    assert frontend_after.digests == frontend_before.digests


class _EmptyRegistry:
    def query_entries(self, *args: object, **kwargs: object) -> list[object]:
        return []

    def get(self, profile_id: str) -> None:
        return None

    def list_all(self) -> list[object]:
        return []

    def list_by_family(self, connector_family: str) -> list[object]:
        return []


class _SourceSnapshot:
    def __init__(self, *, root: Path, paths: tuple[str, ...]) -> None:
        self.paths = paths
        self.bytes_by_path = {path: (root / path).read_bytes() for path in paths}
        self.digests = {
            path: hashlib.sha256(payload).hexdigest()
            for path, payload in self.bytes_by_path.items()
        }
        self.partition = dict(
            sorted(Counter(Path(path).suffix or "<extensionless>" for path in paths).items())
        )


def _source_snapshot(repository_root: Path, pathspec: str) -> _SourceSnapshot:
    raw = subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            pathspec,
        ],
        check=True,
        capture_output=True,
    ).stdout
    paths = tuple(
        sorted(
            decoded
            for path in raw.split(b"\0")
            if path
            for decoded in (path.decode("utf-8"),)
            if (repository_root / decoded).is_file()
        )
    )
    assert paths
    return _SourceSnapshot(root=repository_root, paths=paths)


def _lex_schema_issues(connection: duckdb.DuckDBPyConnection) -> dict[str, object]:
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    }
    missing_tables = sorted(set(LEX_TABLES) - tables)
    missing_columns = {}
    for table, required in LEX_REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        present = {str(row[0]) for row in connection.execute(f"DESCRIBE {table}").fetchall()}
        absent = sorted(required - present)
        if absent:
            missing_columns[table] = absent
    return {"missing_tables": missing_tables, "missing_columns": missing_columns}


def test_fixture_lex_schema_has_complete_candidate_contract(tmp_path: Path) -> None:
    owner_root = tmp_path / "fixture_data"
    _create_fixture_lex_kg(owner_root)
    lex_path = (
        owner_root
        / "lex"
        / "lex-amendment-only-optimized-20260501-v3"
        / "finalize"
        / "lex_knowledge_graph.duckdb"
    )
    with duckdb.connect(str(lex_path), read_only=True) as connection:
        assert _lex_schema_issues(connection) == {
            "missing_tables": [],
            "missing_columns": {},
        }


def test_fixture_lex_schema_reports_missing_normative_facts(tmp_path: Path) -> None:
    path = tmp_path / "incomplete_lex.duckdb"
    with duckdb.connect(str(path)) as connection:
        connection.execute(
            "CREATE TABLE lex_rule_thresholds (threshold_id VARCHAR, fact_id VARCHAR)"
        )
        issues = _lex_schema_issues(connection)
    assert "lex_normative_facts" in issues["missing_tables"]
    assert issues["missing_columns"]["lex_rule_thresholds"] == [
        "applies_to",
        "metric",
        "operator",
        "unit",
        "value_decimal",
        "value_text",
    ]


def test_available_real_lex_database_has_complete_candidate_contract() -> None:
    product_root = _product_root()
    lex_path = (
        product_root
        / "production_data/lex/lex-amendment-only-optimized-20260501-v3"
        / "finalize/lex_knowledge_graph.duckdb"
    )
    if not lex_path.is_file():
        pytest.skip("the read-only local Lex owner database is not provisioned")

    with duckdb.connect(str(lex_path), read_only=True) as connection:
        issues = _lex_schema_issues(connection)
        assert issues == {"missing_tables": [], "missing_columns": {}}, (
            f"incomplete real Lex owner schema at {lex_path}: {issues}"
        )
        has_bound_fact = connection.execute(
            """
            SELECT 1
            FROM lex_rule_thresholds AS threshold
            JOIN lex_normative_facts AS fact ON fact.fact_id = threshold.fact_id
            LIMIT 1
            """
        ).fetchone()
    assert has_bound_fact is not None, "the real Lex owner index has no bound threshold facts"


def _insert_legal_norm(
    connection: duckdb.DuckDBPyConnection,
    *,
    nonce: str,
    metric: str,
    threshold_id: str,
    canonical_status: str,
    hallucination_flags: str = "{}",
    effective_to: str | None = None,
) -> None:
    fact_id = f"fact:ds10:{nonce}"
    doc_id = f"doc:ds10:{nonce}"
    subject_id = f"entity:ds10:{nonce}"
    connection.execute(
        """
        INSERT INTO lex_rule_thresholds (
            threshold_id, fact_id, metric, operator, value_decimal, value_text,
            unit, applies_to, metadata, created_at
        ) VALUES (?, ?, ?, '<=', '1', '1', 'unit', ?, '{}', current_timestamp)
        """,
        [threshold_id, fact_id, metric, f"subject_{nonce}"],
    )
    connection.execute(
        """
        INSERT INTO lex_normative_facts (
            fact_id, statement_id, subject_id, predicate, object_id, fact_text,
            confidence, norm_type, action_canon, norm_type_canon, subject_en,
            object_en, source_quote_uk, source_quote_start, source_quote_end,
            thresholds_json, trust_tier, grounding_status, canonical_status,
            reference_resolution_status, structure_quality, constraint_type_canon,
            legal_unit_subtype, route_class, empty_spo_retry_eligible,
            audit_miss_prone, reference_bearing, threshold_bearing,
            fused_confidence, confidence_breakdown_json, consistency_score,
            hallucination_flags_json, quality_band, doc_id, doc_reestr_code,
            doc_name, doc_type, doc_date_acc, doc_status, jurisdiction, top_domain,
            doc_family_id, version_id, provision_anchor, provision_citation,
            effective_from, effective_to, temporal_state, temporal_resolution_status,
            temporal_source_scope, temporal_source_kind, temporal_confidence,
            temporal_provenance_json, extraction_source, gate_score,
            gate_reason_codes, metadata, created_at
        ) VALUES (
            ?, ?, ?, 'defines', ?, ?, 0.99, 'eligibility', 'define',
            'eligibility', ?, ?, 'owner-grounded quote', 0, 20, '{}',
            'high_confidence_norm', 'grounded', ?, 'resolved', '1.0',
            'threshold', 'article', 'legal_authority', false, false, true, true,
            0.99, '{}', 0.99, ?, 'high', ?, 'ds10', 'DS10 generated norm',
            'law', '2026-01-01', 'active', 'UA', 'policy', ?, ?, '1', 'Art. 1',
            '2026-01-01', ?, 'effective', 'resolved', 'document', 'explicit', 0.99,
            '{}', 'ds10_owner_index', 0.99, '[]', '{}', current_timestamp
        )
        """,
        [
            fact_id,
            f"statement:{nonce}",
            subject_id,
            f"object:{nonce}",
            f"Generated norm {nonce}",
            f"Subject {nonce}",
            f"Object {nonce}",
            canonical_status,
            hallucination_flags,
            doc_id,
            f"doc-family:{nonce}",
            f"version:{nonce}",
            effective_to,
        ],
    )
    connection.execute(
        """
        INSERT INTO lex_temporal_audit (
            audit_id, scope, doc_id, fact_id, temporal_state,
            temporal_resolution_status, issue_type, evidence_text_uk, metadata,
            created_at
        ) VALUES (?, 'fact', ?, ?, 'effective', 'resolved', 'none',
                  'owner temporal evidence', '{}', current_timestamp)
        """,
        [f"audit:{nonce}", doc_id, fact_id],
    )
    connection.execute(
        """
        INSERT INTO lex_references (
            reference_id, doc_id, provision_anchor, source_span_start,
            source_span_end, target_raw, ref_type, confidence, metadata, created_at
        ) VALUES (?, ?, '1', 0, 20, 'owner target', 'law', 0.99, '{}',
                  current_timestamp)
        """,
        [f"reference:{nonce}", doc_id],
    )


def _post_search(base_url: str, capability_ref: str, *, top_k: int = 1) -> bytes:
    body = json.dumps(
        {
            "search": {
                "request_id": "search:ds10-free-growth",
                "query_text": capability_ref,
                "construct_refs": [capability_ref],
                "intent": "capability_discovery",
                "required_layers": ["L3"],
                "authority_purpose": "review_capability_candidates",
                "allowed_modes": ["exact", "lexical"],
                "budget": {"top_k": top_k},
                "rule_version": "policyos.ds10.discovery.v1",
            },
            "resource_kinds": ["legal_norm"],
            "audience": "REVIEWER",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    response = httpx.post(
        f"{base_url}/api/v1/control/capabilities/search",
        content=body,
        headers={"content-type": "application/json"},
        timeout=30,
    )
    assert response.status_code == 200
    return response.content


def _wait_until_started(server: uvicorn.Server, thread: threading.Thread) -> None:
    deadline = time.monotonic() + 30
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started and thread.is_alive()


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
