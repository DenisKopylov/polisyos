"""Exercise open-evidence and model-candidate custody through the Runtime API."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.contracts.scholar import SourceSpec
from polisyos.core.security import (
    CellRegistry,
    CellSpec,
    CellTier,
    SPIFFEIdentityProvider,
    TenantSpec,
)
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.fabric.docs import DocSourceSpec
from polisyos.fabric.docs.library import (
    DocumentSpan,
    DocumentTransport,
    begin_document_capture,
    current_document_ref,
    document_representation_sha256,
    persist_http_document,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceModelRecipient,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.routes.context_candidates import (
    ContextCandidateCase,
    ContextCandidateProfile,
)
from polisyos.runtime.http.routes.source_search import SourceSearchProfile
from polisyos.runtime.http.services.control.model_context import (
    ContextCalculation,
    ContextOperand,
    ContextSelection,
    ContextSourceSelection,
)
from polisyos.runtime.http.services.open_source_search import OpenSourceCandidate, PublicSearchGrant
from polisyos.scholar.discover.http_fetch import capture_url_document
from polisyos.scholar.search import providers
from polisyos.scholar.search.models import SearchConstraints
from polisyos.scientist.orchestration.llm.factory import GatewayLLMConfig
from tests.unit.runtime.http.test_local_private_source_routes import _LocalPolicy

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.security import AccessScope


@pytest.fixture
def authenticated_runtime(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Pin temporary test identity keys and execute the repository's real OPA policy."""
    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_ENABLE_DEV_FIXTURE_IDENTITY", "0")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    tenants = ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")
    cells = [
        CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=10) for _ in tenants
    ]
    registry = CellRegistry()
    for tenant, cell in zip(tenants, cells, strict=True):
        registry.register_cell(cell)
        registry.register_tenant(
            TenantSpec(tenant_id=tenant, name=tenant, region=cell.region), cell.cell_id
        )
    issuer, audience, kid = "https://evidence-reader.test/oidc", "polisyos-web", "local-key"
    key = Ed25519PrivateKey.generate()
    identity = SPIFFEIdentityProvider(
        keycloak_issuer_url=issuer,
        keycloak_jwks_uri=f"{issuer}/jwks",
        expected_audience=audience,
        allowed_jwt_kids=frozenset({kid}),
    )
    monkeypatch.setattr(
        identity,
        "_get_jwks_client",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
        ),
    )
    now = datetime.now(UTC)

    def headers(subject: str = "evidence-reader", *, foreign: bool = False) -> dict[str, str]:
        index = int(foreign)
        token = jwt.encode(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "tenant_id": tenants[index],
                "cell_id": cells[index].cell_id,
                "realm_access": {"roles": ["polisyos_analyst"]},
                "amr": ["webauthn"],
                "jti": f"l04-evidence-{index}-{subject}",
                "iat": now - timedelta(seconds=2),
                "exp": now + timedelta(minutes=15),
            },
            key,
            algorithm="EdDSA",
            headers={"kid": kid},
        )
        return {"Authorization": f"Bearer {token}"}

    return SimpleNamespace(
        tenant=tenants[0],
        cell=cells[0].cell_id,
        now=now,
        headers=headers,
        app_args={
            "enable_security_middlewares": True,
            "identity_provider": identity,
            "cell_registry": registry,
            "opa_client": _LocalPolicy(),
        },
    )


def test_http_startup_does_not_require_the_pinned_proving_ground_case(tmp_path: Path) -> None:
    """A clean interpreter must load the service without opening replay-only inputs."""
    probe = """
import sys

def deny_pinned_request(event, args):
    if event == "open" and str(args[0]).endswith("layer3_gx_pinned_request.json"):
        raise AssertionError("HTTP startup attempted to read the pinned G5 replay")

sys.addaudithook(deny_pinned_request)
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.services.control.model_context import produce_context_candidate
assert callable(create_runtime_api_app) and callable(produce_context_candidate)
"""
    subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        check=True,
        timeout=90,
    )


def test_source_search_checks_authenticated_scope_and_public_projection(
    authenticated_runtime: SimpleNamespace, tmp_path: Path
) -> None:
    local = authenticated_runtime
    base = "https://training.example/source"
    library = FileSystemCAS(tmp_path / "document-library")
    note = b"The user's registered source describes local shop transactions."
    with tenant_scope(None, tenant_id=local.tenant, cell_id=local.cell):
        captured = persist_http_document(
            cas=library,
            fact_log_root=tmp_path / "captured-source-events",
            source=DocSourceSpec(
                canonical_url=base, license="local-training-material", retrieved_at=local.now
            ),
            mime="text/plain",
            raw_bytes=note,
            transport=DocumentTransport(
                requested_url=base,
                final_url=base,
                redirect_chain=(),
                status_code=200,
                content_type="text/plain",
                retrieved_at=local.now,
                byte_size=len(note),
                max_bytes=4096,
            ),
            attempt=begin_document_capture(library, base),
        )
    selected = captured.representation_ref
    looked_up: list[tuple[str, str]] = []

    def source_lookup(scope: AccessScope, source_id: str) -> OpenSourceCandidate | None:
        looked_up.append((scope.tenant_id, source_id))
        if source_id != "registered-note":
            return None
        artifact_ref = current_document_ref(library, base)
        if artifact_ref is None:
            return None
        return OpenSourceCandidate(
            source_id=source_id,
            title="Training note",
            reason="test-local-source-registry",
            url=base,
            source_ref=artifact_ref,
        )

    public_query = "coin cash rounding"
    catalog_query = "population"
    discussion_query = "Federal Reserve"
    run_live = os.getenv("POLISYOS_L04_LIVE_SEARCH") == "1"
    app = create_runtime_api_app(
        cas_root=tmp_path / "runtime_cas",
        source_search=SourceSearchProfile(
            scopes=frozenset({(local.tenant, local.cell)}),
            public_grants=(
                (
                    PublicSearchGrant(family="academic", query=public_query, locale="en"),
                    PublicSearchGrant(family="catalog", query=catalog_query, locale="en"),
                    PublicSearchGrant(
                        family="media",
                        query=discussion_query,
                        locale="en",
                        media_provider="checknews",
                    ),
                    PublicSearchGrant(family="social", query=discussion_query, locale="en"),
                )
                if run_live
                else ()
            ),
            source_lookup=source_lookup,
        ),
        **local.app_args,
    )
    route = "/api/v1/evidence/source-search"
    body = {
        "question": "Local case evidence question",
        "variants": [
            {"query": public_query, "locale": "en", "families": ["academic", "web"]},
            {"query": catalog_query, "locale": "en", "families": ["catalog"]},
            {"query": discussion_query, "locale": "en", "families": ["media", "social"]},
        ],
        "added_source_ids": ["registered-note", "unregistered"],
    }
    with TestClient(app) as client:
        assert client.post(route, json=body).status_code in {401, 403}
        assert client.post(route, json=body, headers=local.headers(foreign=True)).status_code == 404
        assert looked_up == []
        observation = client.post(route, json=body, headers=local.headers())
    assert observation.status_code == 200, observation.text
    assert observation.headers["Cache-Control"] == "no-store"
    response = observation.json()
    report = response["report"]
    assert report["tenant_id"] == local.tenant and report["cell_id"] == local.cell
    assert report["coverage"] == "partial"
    attempt_states = {attempt["family"]: attempt["state"] for attempt in report["attempts"][:5]}
    assert attempt_states["web"] == "forbidden"
    assert attempt_states["academic"] == ("hits" if run_live else "forbidden")
    if run_live:
        assert attempt_states["catalog"] in {"hits", "bounded_no_hit", "incomplete"}
        assert report["attempts"][2]["returned_count"] is not None
        assert attempt_states["media"] == attempt_states["social"] == "hits"
    else:
        assert [attempt_states[family] for family in ("catalog", "media", "social")] == [
            "forbidden",
            "forbidden",
            "forbidden",
        ]
    assert report["attempts"][5]["candidates"][0]["source_ref"] == selected.model_dump(mode="json")
    assert report["attempts"][6]["state"] in {"unavailable", "forbidden"}
    assert "Local case evidence question" not in observation.text
    assert looked_up == [(local.tenant, "registered-note"), (local.tenant, "unregistered")]
    stored_ref = ArtifactRef.model_validate(response["artifact_ref"])
    store = FileSystemCAS(tmp_path / "runtime_cas").for_tenant(local.tenant, local.cell)
    assert json.loads(store.get_bytes(stored_ref)) == report
    (tmp_path / "runtime-search-witness.json").write_text(observation.text, encoding="utf-8")


def test_source_search_distinguishes_disabled_family_from_denial_and_observed_zero(
    authenticated_runtime: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = authenticated_runtime
    date_end = date(2024, 8, 30)
    public_query = "municipal insulation effectiveness"
    counter_query = "municipal insulation measured failure 1891"
    denied_query = "private local case note"
    calls: list[tuple[str, str]] = []

    async def read_provider(url: str, *, headers: dict[str, str], timeout_s: float) -> str:
        del headers, timeout_s
        parts = urlsplit(url)
        query = parse_qs(parts.query)["search"][0]
        calls.append((parts.hostname or "", query))
        results = (
            [
                {
                    "id": "https://openalex.org/W123",
                    "title": "Measured insulation outcomes",
                    "publication_date": "2024-03-02",
                }
            ]
            if query == public_query
            else []
        )
        return json.dumps({"results": results})

    monkeypatch.setattr(providers, "_read_strict_url_text", read_provider)
    app = create_runtime_api_app(
        cas_root=tmp_path / "runtime",
        source_search=SourceSearchProfile(
            scopes=frozenset({(local.tenant, local.cell)}),
            public_grants=(
                PublicSearchGrant(
                    family="academic", query=public_query, locale="en", date_end=date_end
                ),
                PublicSearchGrant(family="web", query=public_query, locale="en", date_end=date_end),
                PublicSearchGrant(
                    family="academic",
                    query=counter_query,
                    locale="en",
                    formulation="counterevidence",
                    date_end=date_end,
                ),
            ),
            enabled_external_families=("academic",),
        ),
        **local.app_args,
    )
    body = {
        "question": "What changed after insulation in the selected municipal cohort?",
        "date_end": date_end.isoformat(),
        "variants": [
            {"query": public_query, "locale": "en", "families": ["academic", "web"]},
            {
                "query": counter_query,
                "locale": "en",
                "families": ["academic"],
                "formulation": "counterevidence",
            },
            {"query": denied_query, "locale": "en", "families": ["academic"]},
        ],
    }
    with TestClient(app) as client:
        observation = client.post(
            "/api/v1/evidence/source-search", json=body, headers=local.headers()
        )
    assert observation.status_code == 200, observation.text
    report = observation.json()["report"]
    assert report["coverage"] == "partial"
    assert [(row["state"], row["reason"], row["returned_count"]) for row in report["attempts"]] == [
        ("hits", "provider_candidates_returned", 1),
        ("unavailable", "search_family_disabled", None),
        ("bounded_no_hit", "provider_returned_empty_page_in_selected_scope", 0),
        ("forbidden", "exact_public_query_grant_missing", None),
    ]
    assert sorted(calls) == [
        ("api.openalex.org", public_query),
        ("api.openalex.org", counter_query),
    ]
    assert denied_query not in observation.text
    ref = ArtifactRef.model_validate(observation.json()["artifact_ref"])
    fresh = FileSystemCAS(tmp_path / "runtime").for_tenant(local.tenant, local.cell)
    assert json.loads(fresh.get_bytes(ref)) == report


def test_model_candidate_reads_exact_rights_and_independent_calculation(
    authenticated_runtime: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_url = os.getenv("POLISYOS_L04_LOCAL_GATEWAY")
    model = os.getenv("POLISYOS_L04_LOCAL_MODEL")
    if not base_url or not model:
        pytest.skip("Requires the local inference profile and model")
    local = authenticated_runtime
    documents = {
        "/official": ("official_document", "The signed register recorded 12 sites in 2024."),
        "/commentary": ("secondary_commentary", "The commentary reported 10 sites in 2024."),
        "/optional": ("background", "Supplementary background text. " * 25),
    }

    class SourceOrigin(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = documents[self.path][1].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), SourceOrigin)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    holder = SourceHolder(issuer_id="holder", tenant_id="source-tenant", cell_id="source-cell")
    key = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite",
        holder_keys={holder: key.public_key().public_bytes_raw()},
    )
    cas = FileSystemCAS(tmp_path / "candidate-library")
    selected_sources: list[ContextSourceSelection] = []
    grant_events: list[str] = []
    try:
        with tenant_scope(None, tenant_id=local.tenant, cell_id=local.cell):
            for index, (path, (role, text)) in enumerate(documents.items(), start=1):
                source_url = f"http://127.0.0.1:{server.server_port}{path}"
                captured = capture_url_document(
                    SourceSpec(
                        kind="url",
                        url=source_url,
                        canonical_url=source_url,
                        license="local-training-material",
                        props={"source_type": role},
                    ),
                    cas=cas,
                    fact_log_root=tmp_path / "capture-events",
                    constraints=SearchConstraints(
                        allowed_domains=["127.0.0.1"], allow_private_networks=True
                    ),
                    timeout_s=3,
                    user_agent="PolicyOS-L04-local-check",
                    max_bytes=4096,
                )
                assert captured.status == "complete"
                assert current_document_ref(cas, source_url) == captured.representation_ref
                grant = SourceUseGrant(
                    grant_id=f"source-{index}",
                    source_id=captured.representation.doc_source_id,
                    source_sha256=document_representation_sha256(captured.representation_ref),
                    purpose="case-explanation",
                    audience="research-desk",
                    window=SourceDateWindow(start=date(2024, 1, 1), end=date(2024, 12, 31)),
                    holder=holder,
                    recipient=SourceRecipient(
                        tenant_id=local.tenant, cell_id=local.cell, subject="evidence-reader"
                    ),
                    effects=("read", "model", "derive", "release"),
                    model_recipients=(
                        SourceModelRecipient(
                            provider="training-gateway",
                            model=model,
                            url=base_url.rstrip("/"),
                        ),
                    ),
                    rights_revision=1,
                    legal_profile="training-profile",
                    storage_profile="restricted-archive",
                    issued_at=local.now - timedelta(minutes=1),
                    effective_at=local.now - timedelta(seconds=1),
                    expires_at=local.now + timedelta(minutes=10),
                )
                grant_events.append(
                    rights.issue(
                        SignedSourceUseGrant(
                            grant=grant, signature=key.sign(grant.signature_payload()).hex()
                        )
                    )
                )
                request_fields = grant.model_dump(include=set(SourceUseRequest.model_fields))
                quote = text.rstrip()
                selected_sources.append(
                    ContextSourceSelection(
                        request=SourceUseRequest.model_validate(request_fields),
                        representation_ref=captured.representation_ref,
                        span=DocumentSpan(
                            locator=FragmentLocator(
                                anchor_kind=AnchorKind.PARAGRAPH,
                                offset_start=0,
                                offset_end=len(quote),
                            ),
                            quote=quote,
                        ),
                    )
                )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    selection = ContextSelection(
        case_id="training-case",
        case_edition="edition-2024",
        task_role="case-explanation",
        audience="research-desk",
        question="What is 12 sites from span-1 minus 10 sites from span-2? Explain the source roles.",
        max_context_chars=200,
        sources=tuple(selected_sources),
        calculation=ContextCalculation(
            left=ContextOperand(citation_id="span-1", quantity="12"),
            right=ContextOperand(citation_id="span-2", quantity="10"),
            unit="sites",
        ),
    )
    from tests._helpers.context_candidate import bound_context_case

    case = bound_context_case(
        local,
        tmp_path,
        monkeypatch,
        rights,
        cas,
        GatewayLLMConfig(
            base_url=base_url,
            api_key="",
            timeout_s=20,
            max_retries=0,
            default_provider="training-gateway",
        ),
        model,
        "evidence-reader",
        selection,
    )
    wrong_case = ContextCandidateCase(
        tenant_id=case.tenant_id,
        cell_id=case.cell_id,
        subject=case.subject,
        selection=selection.model_copy(update={"case_id": "different-case"}),
        gateway=case.gateway,
        model=case.model,
    )
    app = create_runtime_api_app(
        cas_root=tmp_path / "runtime_cas",
        context_candidates=ContextCandidateProfile(cas, rights, (case, wrong_case)),
        **local.app_args,
    )
    route = "/api/v1/evidence/context-candidates/training-case"
    with TestClient(app) as client:
        unauthorized = client.post(route, headers=local.headers("different-analyst"))
        assert unauthorized.status_code == 404
        preview = client.post(route + "/proposal", headers=local.headers())
        assert preview.status_code == 200, preview.text
        selection_ref = {
            field: preview.json()[field] for field in ("proposal_id", "profile_id", "digest")
        }
        produced = client.post(route + "/confirm", headers=local.headers(), json=selection_ref)
        assert produced.status_code == 200, produced.text
        ref = produced.json()
        params = {
            "artifact_id": ref["artifact_id"],
            "manifest_profile_sha256": ref["manifest_profile_sha256"],
        }
        denied = client.get(route, params=params, headers=local.headers(foreign=True))
        assert denied.status_code == 404
        wrong = client.get(
            route.replace("training-case", "different-case"), params=params, headers=local.headers()
        )
        assert wrong.status_code == 200
        assert wrong.json()["status"] == "blocked"
        assert not wrong.json()["citations"]
        artifact_path = f"/api/v1/artifacts/{ref['artifact_id']}/content"
        generic = client.get(artifact_path, headers=local.headers())
        assert generic.status_code in {403, 404}
        live = client.get(route, params=params, headers=local.headers())
        assert live.status_code == 200, live.text
        assert live.headers["Cache-Control"] == "no-store"
        candidate = live.json()
        assert candidate.get("audit"), candidate
        assert candidate["audit"]["model"] == model, candidate
        assert candidate["audit"]["provider_response_id"]
        assert candidate["authoritative_for"] == []
        assert candidate["independent_calculation"]["difference"] == "2", candidate
        assert candidate["status"] == "candidate_unverified", candidate
        assert [quote["source_type"] for quote in candidate["citations"]] == [
            "official_document",
            "secondary_commentary",
        ]
        assert candidate["citations"][0]["representation_ref"] == selected_sources[
            0
        ].representation_ref.model_dump(mode="json")
        assert candidate["omissions"] == [
            {"citation_id": "span-3", "reason": "context_budget_exhausted"}
        ]
        revocation = SourceUseRevocation(
            grant_id=selected_sources[0].request.grant_id,
            grant_event_sha256=grant_events[0],
            holder=holder,
            rights_revision=2,
            reason="holder-withdrew-grant",
            issued_at=datetime.now(UTC),
        )
        rights.revoke(
            SignedSourceUseRevocation(
                revocation=revocation, signature=key.sign(revocation.signature_payload()).hex()
            )
        )
        revoked = client.get(route, params=params, headers=local.headers())
        assert revoked.status_code == 200
        assert revoked.json()["status"] == "blocked"
        assert not revoked.json()["citations"]
    (tmp_path / "runtime-context-witness.json").write_text(
        json.dumps(
            {
                "ref": ref,
                "candidate": candidate,
                "wrong_case": wrong.json(),
                "revoked": revoked.json(),
                "generic_content_status": generic.status_code,
                "foreign_cell_status": denied.status_code,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
