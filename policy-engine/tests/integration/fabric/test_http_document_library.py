"""Exercise the served representations and the fresh Fabric exact-use reader."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Event, Thread
from typing import TYPE_CHECKING

import aiohttp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pypdf import PdfWriter
from pypdf.generic import ContentStream, DecodedStreamObject, DictionaryObject, NameObject

from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.canon import content_hash
from polisyos.core.contracts.scholar import SourceSpec
from polisyos.core.security import AccessScope, PIIAccessLevel, PolicyOSRole
from polisyos.fabric.connectors.base import ConnectionConfig, FetchRequest
from polisyos.fabric.connectors.sources.ckan_catalog import CKANCatalogConnector
from polisyos.fabric.connectors.types import FetchError
from polisyos.fabric.docs import (
    DocSourceSpec,
    DocumentRole,
    DocValidationError,
    document_role_from_meta,
)
from polisyos.fabric.docs.backends.pdf import (
    PDF_TEXT_CHARACTER_LIMIT_ENV,
    PDF_TEXT_PAGE_LIMIT_ENV,
)
from polisyos.fabric.docs.library import (
    DocumentSpan,
    DocumentTransport,
    begin_document_capture,
    current_document_ref,
    document_representation_sha256,
    persist_http_document,
    read_document_span,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.ir.world import DocMeta
from polisyos.scholar.discover.http_fetch import capture_url_document
from polisyos.scholar.orchestrator.errors import ScholarAcquireError
from polisyos.scholar.search.models import SearchConstraints

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from polisyos.fabric.docs.library import DocumentCaptureResult

_QUOTE = "18 kg per 100 households"
_HTML = f"<html><p>Metered demand: {_QUOTE}</p></html>".encode()


def _pdf(*page_contents: tuple[tuple[str, int, int], ...]) -> bytes:
    writer = PdfWriter()
    for rows in page_contents:
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        operations = [f"BT /F1 12 Tf 1 0 0 1 {x} {y} Tm ({value}) Tj ET" for value, x, y in rows]
        stream = DecodedStreamObject()
        stream.set_data("\n".join(operations).encode())
        page.replace_contents(ContentStream(stream, writer))
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


_cover = (("Measurements and methodology", 72, 720),)
_table = (
    ("Indicator", 72, 720),
    ("Reported value", 300, 720),
    ("Metered demand", 72, 690),
    (_QUOTE, 300, 690),
)


@contextmanager
def _serve(
    responses: dict[str, tuple[bytes, str, str]],
    *,
    pause: tuple[str, Event, Event] | None = None,
    status: int = 200,
) -> Iterator[str]:
    class FixtureHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body, mime, etag = responses[self.path]
            if pause and etag == pause[0]:
                pause[1].set()
                if not pause[2].wait(timeout=10):
                    self.send_error(503)
                    return
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _capture(
    *,
    url: str,
    cas: FileSystemCAS,
    tmp_path: Path,
    language: str | None = None,
    document_role: DocumentRole | None = None,
    title: str = "Municipal notice",
) -> DocumentCaptureResult:
    props = {
        "publisher": "Municipal Data Office",
        "source_type": "official_statistics",
        "title": title,
    }
    if language is not None:
        props["language"] = language
    if document_role is not None:
        props["document_role"] = document_role
    return capture_url_document(
        SourceSpec(
            kind="url",
            canonical_url=url,
            url=url,
            license="local acceptance fixture",
            props=props,
        ),
        cas=cas,
        fact_log_root=tmp_path / "facts",
        timeout_s=6,
        user_agent="polisyos-l04-local",
        max_bytes=1_000_000,
        constraints=SearchConstraints(allow_private_networks=True, allowed_domains=["127.0.0.1"]),
    )


def _rights_fixture(
    tmp_path: Path,
) -> tuple[Ed25519PrivateKey, SourceRightsJournal, SourceHolder, SourceRecipient, AccessScope]:
    holder = SourceHolder(issuer_id="statistics-office", tenant_id="publisher", cell_id="web")
    recipient = SourceRecipient(tenant_id="research", cell_id="analysis", subject="reader")
    scope = AccessScope(
        tenant_id=recipient.tenant_id,
        cell_id=recipient.cell_id,
        principal_type="user",
        user_sub=recipient.subject,
        roles=frozenset({PolicyOSRole.VIEWER}),
        max_pii_tier=PIIAccessLevel.LOW,
        mfa_verified=True,
    )
    key = Ed25519PrivateKey.generate()
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite3",
        holder_keys={holder: key.public_key().public_bytes_raw()},
    )
    return key, rights, holder, recipient, scope


def _request(
    capture: DocumentCaptureResult, *, purpose: str, audience: str, grant: str
) -> SourceUseRequest:
    return SourceUseRequest(
        grant_id=grant,
        source_id=capture.representation.doc_source_id,
        source_sha256=document_representation_sha256(capture.representation_ref),
        purpose=purpose,
        audience=audience,
        window=SourceDateWindow(start=date(2024, 1, 1), end=date(2024, 12, 31)),
    )


def _grant(
    request: SourceUseRequest,
    *,
    key: Ed25519PrivateKey,
    rights: SourceRightsJournal,
    holder: SourceHolder,
    recipient: SourceRecipient,
    expired: bool = False,
) -> str:
    now = datetime.now(UTC)
    grant = SourceUseGrant(
        **request.model_dump(mode="python"),
        holder=holder,
        recipient=recipient,
        effects=("read", "derive", "release"),
        rights_revision=1,
        legal_profile="publication-consent",
        storage_profile="versioned-source",
        issued_at=now - timedelta(days=3),
        effective_at=now - timedelta(days=2),
        expires_at=now + timedelta(days=-1 if expired else 1),
    )
    return rights.issue(
        SignedSourceUseGrant(grant=grant, signature=key.sign(grant.signature_payload()).hex())
    )


def _span(
    cas: FileSystemCAS, capture: DocumentCaptureResult, *, page: int | None, quote: str = _QUOTE
) -> DocumentSpan:
    text = load_core_json_artifact(cas, capture.representation.normalized_ref)["text"]
    start = text.index(quote)
    return DocumentSpan(
        locator=FragmentLocator(
            anchor_kind=AnchorKind.TABLE if page else AnchorKind.PARAGRAPH,
            page_start=page,
            page_end=page,
            offset_start=start,
            offset_end=start + len(quote),
        ),
        quote=quote,
    )


@pytest.mark.integration
def test_exact_http_html_and_pdf_have_independent_current_reuse(tmp_path: Path) -> None:
    original_pdf = _pdf(_cover, _table)
    fixture = {
        "/docs/report": (_HTML, "text/html", '"html-1"'),
        "/stats/versioned.pdf": (original_pdf, "application/pdf", '"pdf-1"'),
    }
    cas = FileSystemCAS(tmp_path / "cas")
    key, rights, holder, recipient, scope = _rights_fixture(tmp_path)
    with _serve(fixture) as url:
        html = _capture(url=url + "/docs/report", cas=cas, tmp_path=tmp_path)
        pdf = _capture(url=url + "/stats/versioned.pdf", cas=cas, tmp_path=tmp_path)
        fixture["/stats/versioned.pdf"] = (
            _pdf((("Revised methodology", 72, 720),), _table),
            "application/pdf",
            '"pdf-2"',
        )
        updated = _capture(url=url + "/stats/versioned.pdf", cas=cas, tmp_path=tmp_path)
        assert current_document_ref(cas, url + "/stats/versioned.pdf") == updated.representation_ref

    fresh = FileSystemCAS(tmp_path / "cas")
    assert fresh.get_bytes(pdf.representation.raw_ref) == original_pdf
    assert fresh.get_bytes(updated.representation.raw_ref) == fixture["/stats/versioned.pdf"][0]
    assert pdf.representation.doc_version_id != updated.representation.doc_version_id
    assert pdf.representation.transport.etag == '"pdf-1"'
    assert updated.representation.transport.etag == '"pdf-2"'
    assert pdf.representation.transport.status_code == 200

    html_use = _request(html, purpose="research", audience="research-team", grant="html")
    pdf_use = _request(pdf, purpose="statistics", audience="review-team", grant="pdf")
    html_span, pdf_span = _span(fresh, html, page=None), _span(fresh, pdf, page=2)
    _grant(html_use, key=key, rights=rights, holder=holder, recipient=recipient)
    read_html = read_document_span(
        cas=fresh,
        rights=rights,
        scope=scope,
        request=html_use,
        representation_ref=html.representation_ref,
        span=html_span,
    )
    html_meta = load_core_json_artifact(fresh, html.representation.doc_meta_ref)
    assert "document_role" not in html_meta["props"]
    assert read_html.quote == _QUOTE
    assert read_html.document_role is None
    assert read_html.document_role_authority == "source_annotation_only"
    with pytest.raises(SourceAccessRefusal, match="document_exact_representation_mismatch"):
        read_document_span(
            cas=fresh,
            rights=rights,
            scope=scope,
            request=html_use,
            representation_ref=pdf.representation_ref,
            span=pdf_span,
        )
    with pytest.raises(SourceAccessRefusal, match="source_grant_unknown"):
        read_document_span(
            cas=fresh,
            rights=rights,
            scope=scope,
            request=pdf_use,
            representation_ref=pdf.representation_ref,
            span=pdf_span,
        )

    pdf_event = _grant(pdf_use, key=key, rights=rights, holder=holder, recipient=recipient)
    kwargs = {
        "cas": fresh,
        "rights": rights,
        "scope": scope,
        "request": pdf_use,
        "representation_ref": pdf.representation_ref,
        "span": pdf_span,
    }
    read_pdf = read_document_span(**kwargs)
    assert read_pdf.quote == read_html.quote == _QUOTE
    assert "Metered demand" in read_pdf.context
    assert "Reported value" in read_pdf.context
    assert "Measurements and methodology" not in read_pdf.context
    assert read_pdf.locator.page_start == 2
    assert read_pdf.raw_sha256 == content_hash(original_pdf, prefix=True)
    assert read_pdf.grant_event_sha256 == pdf_event
    assert (read_pdf.purpose, read_pdf.audience) == ("statistics", "review-team")
    assert read_pdf.recipient == recipient
    assert read_pdf.publisher == "Municipal Data Office"

    for field in ("audience", "purpose"):
        with pytest.raises(SourceAccessRefusal, match="source_grant_request_mismatch"):
            read_document_span(
                **(kwargs | {"request": pdf_use.model_copy(update={field: "wrong"})})
            )
    with pytest.raises(SourceAccessRefusal, match="source_grant_recipient_mismatch"):
        read_document_span(**(kwargs | {"scope": replace(scope, tenant_id="wrong-tenant")}))
    with pytest.raises(SourceAccessRefusal, match="document_exact_representation_mismatch"):
        read_document_span(**(kwargs | {"representation_ref": updated.representation_ref}))
    ref = pdf.representation_ref
    alternate_profile = fresh.put_json(
        load_core_json_artifact(fresh, ref),
        PutOptions(kind=ref.kind, media_type=ref.media_type),
        return_selected_profile=True,
    )
    assert alternate_profile.artifact_id == ref.artifact_id
    assert alternate_profile.manifest_profile_sha256 != ref.manifest_profile_sha256
    with pytest.raises(SourceAccessRefusal, match="document_exact_representation_mismatch"):
        read_document_span(**(kwargs | {"representation_ref": alternate_profile}))
    with pytest.raises(SourceAccessRefusal, match="source_grant_effect_forbidden"):
        read_document_span(**kwargs, effect="model")
    wrong_page = pdf_span.locator.model_copy(update={"page_start": 1, "page_end": 1})
    with pytest.raises(SourceAccessRefusal, match="document_page_mismatch"):
        read_document_span(
            **(kwargs | {"span": pdf_span.model_copy(update={"locator": wrong_page})})
        )
    with pytest.raises(SourceAccessRefusal, match="document_quote_mismatch"):
        read_document_span(
            **(kwargs | {"span": pdf_span.model_copy(update={"quote": "18 kg per 10 households"})})
        )
    expired = pdf_use.model_copy(update={"grant_id": "expired"})
    _grant(expired, key=key, rights=rights, holder=holder, recipient=recipient, expired=True)
    with pytest.raises(SourceAccessRefusal, match="source_grant_expired"):
        read_document_span(**(kwargs | {"request": expired}))
    revocation = SourceUseRevocation(
        grant_id=pdf_use.grant_id,
        grant_event_sha256=pdf_event,
        holder=holder,
        rights_revision=2,
        reason="withdrawn",
        issued_at=datetime.now(UTC),
    )
    rights.revoke(
        SignedSourceUseRevocation(
            revocation=revocation,
            signature=key.sign(revocation.signature_payload()).hex(),
        )
    )
    with pytest.raises(SourceAccessRefusal, match="source_grant_revoked"):
        read_document_span(**kwargs)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "language", "document_role", "sentence"),
    [
        (
            "/ru",
            "ru",
            "source_document",
            "Компенсация не предоставляется, если месячный доход превышает 20 000 рублей.",
        ),
        (
            "/uk",
            "uk",
            "original_version",
            "Допомога не надається, якщо місячний дохід перевищує 30 000 гривень.",
        ),
    ],
)
def test_exact_reader_preserves_russian_and_ukrainian_negation_and_document_role(
    tmp_path: Path, path: str, language: str, document_role: DocumentRole, sentence: str
) -> None:
    body = f"<html><body><p>{sentence}</p></body></html>".encode()
    cas = FileSystemCAS(tmp_path / "cas")
    with _serve({path: (body, "text/html; charset=utf-8", f"{path}-1")}) as root:
        capture = _capture(
            url=root + path,
            cas=cas,
            tmp_path=tmp_path,
            language=language,
            document_role=document_role,
        )

    assert capture.status == "complete"
    assert capture.representation.normalized_ref is not None
    meta = load_core_json_artifact(cas, capture.representation.doc_meta_ref)
    assert meta["props"]["document_role"] == document_role
    assert meta["language"] == language
    with pytest.raises(SourceAccessRefusal, match="document_role_invalid"):
        document_role_from_meta(
            DocMeta.model_validate(
                meta | {"props": dict(meta["props"]) | {"document_role": "current_law"}}
            )
        )
    text = load_core_json_artifact(cas, capture.representation.normalized_ref)["text"]
    start = text.index(sentence)
    span = DocumentSpan(
        locator=FragmentLocator(
            anchor_kind=AnchorKind.PARAGRAPH,
            offset_start=start,
            offset_end=start + len(sentence),
        ),
        quote=sentence,
    )
    key, rights, holder, recipient, scope = _rights_fixture(tmp_path)
    request = _request(
        capture, purpose="policy-review", audience="review-team", grant=f"{language}-role"
    )
    _grant(request, key=key, rights=rights, holder=holder, recipient=recipient)

    opened = read_document_span(
        cas=cas,
        rights=rights,
        scope=scope,
        request=request,
        representation_ref=capture.representation_ref,
        span=span,
    )

    assert opened.quote == sentence
    assert ("не предоставляется" in sentence) if language == "ru" else ("не надається" in sentence)
    assert opened.document_role == document_role
    assert opened.document_role_authority == "source_annotation_only"
    assert opened.raw_sha256 == content_hash(body, prefix=True)
    assert opened.doc_version_id == capture.representation.doc_version_id


@pytest.mark.integration
def test_document_role_changes_exact_representation_without_changing_raw_hash(
    tmp_path: Path,
) -> None:
    body = b"<html><body><p>Annual notice</p></body></html>"
    canonical_url = "https://source.example.test/same"
    retrieved_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    transport = DocumentTransport(
        requested_url=canonical_url,
        final_url=canonical_url,
        redirect_chain=(),
        status_code=200,
        content_type="text/html; charset=utf-8",
        retrieved_at=retrieved_at,
        byte_size=len(body),
        max_bytes=8192,
    )
    cas = FileSystemCAS(tmp_path / "cas")

    def capture_role(document_role: DocumentRole) -> DocumentCaptureResult:
        return persist_http_document(
            cas=cas,
            fact_log_root=tmp_path / "facts",
            source=DocSourceSpec(
                canonical_url=canonical_url,
                license="local acceptance fixture",
                retrieved_at=retrieved_at,
                language="en",
                source_type="official_statistics",
                title="Annual notice",
                publisher="Municipal Data Office",
                document_role=document_role,
            ),
            mime="text/html",
            raw_bytes=body,
            transport=transport,
            attempt=begin_document_capture(cas, canonical_url),
        )

    source_document = capture_role("source_document")
    amendment_proposal = capture_role("amendment_proposal")
    source_meta = load_core_json_artifact(cas, source_document.representation.doc_meta_ref)
    proposal_meta = load_core_json_artifact(cas, amendment_proposal.representation.doc_meta_ref)
    assert (
        source_document.representation.raw_ref.artifact_id
        == amendment_proposal.representation.raw_ref.artifact_id
    )
    assert (
        source_document.representation.doc_version_id
        == amendment_proposal.representation.doc_version_id
    )
    assert source_meta["props"]["title"] == proposal_meta["props"]["title"]
    assert source_meta["props"]["document_role"] == "source_document"
    assert proposal_meta["props"]["document_role"] == "amendment_proposal"
    assert (
        source_document.representation.doc_meta_ref
        != amendment_proposal.representation.doc_meta_ref
    )
    assert source_document.representation_ref != amendment_proposal.representation_ref
    assert document_representation_sha256(source_document.representation_ref) != (
        document_representation_sha256(amendment_proposal.representation_ref)
    )


def test_doc_source_role_rejects_unknown_value_and_absence_stays_optional() -> None:
    with pytest.raises(DocValidationError, match="document_role_invalid"):
        DocSourceSpec(
            canonical_url="https://source.example.test/law",
            license="controlled test source",
            document_role="current_law",  # type: ignore[arg-type]
        )
    source = DocSourceSpec(
        canonical_url="https://source.example.test/law",
        license="controlled test source",
    )
    assert source.document_role is None


@pytest.mark.integration
def test_number_change_at_same_url_rejects_the_old_exact_quote(tmp_path: Path) -> None:
    old_sentence = "Компенсация не предоставляется при доходе выше 20 000 рублей."
    new_sentence = "Компенсация не предоставляется при доходе выше 25 000 рублей."
    old_body = f"<html><body><p>{old_sentence}</p></body></html>".encode()
    new_body = f"<html><body><p>{new_sentence}</p></body></html>".encode()
    responses = {"/notice": (old_body, "text/html; charset=utf-8", "notice-v1")}
    cas = FileSystemCAS(tmp_path / "cas")
    with _serve(responses) as root:
        before = _capture(
            url=root + "/notice",
            cas=cas,
            tmp_path=tmp_path,
            language="ru",
            document_role="source_document",
        )
        responses["/notice"] = (new_body, "text/html; charset=utf-8", "notice-v2")
        after = _capture(
            url=root + "/notice",
            cas=cas,
            tmp_path=tmp_path,
            language="ru",
            document_role="source_document",
        )

    before_meta = load_core_json_artifact(cas, before.representation.doc_meta_ref)
    after_meta = load_core_json_artifact(cas, after.representation.doc_meta_ref)
    assert before_meta["props"]["title"] == after_meta["props"]["title"]
    assert before.representation.canonical_url == after.representation.canonical_url
    assert before.representation.doc_source_id == after.representation.doc_source_id
    assert before.representation.doc_version_id != after.representation.doc_version_id
    assert before.representation.raw_ref.artifact_id != after.representation.raw_ref.artifact_id
    assert before.representation_ref != after.representation_ref
    assert document_representation_sha256(
        before.representation_ref
    ) != document_representation_sha256(after.representation_ref)

    key, rights, holder, recipient, scope = _rights_fixture(tmp_path)
    old_request = _request(
        before, purpose="policy-review", audience="review-team", grant="notice-v1"
    )
    new_request = _request(
        after, purpose="policy-review", audience="review-team", grant="notice-v2"
    )
    _grant(old_request, key=key, rights=rights, holder=holder, recipient=recipient)
    _grant(new_request, key=key, rights=rights, holder=holder, recipient=recipient)

    old_text = load_core_json_artifact(cas, before.representation.normalized_ref)["text"]
    new_text = load_core_json_artifact(cas, after.representation.normalized_ref)["text"]
    old_start = old_text.index(old_sentence)
    old_span = DocumentSpan(
        locator=FragmentLocator(
            anchor_kind=AnchorKind.PARAGRAPH,
            offset_start=old_start,
            offset_end=old_start + len(old_sentence),
        ),
        quote=old_sentence,
    )
    new_start = new_text.index(new_sentence)
    new_span = DocumentSpan(
        locator=FragmentLocator(
            anchor_kind=AnchorKind.PARAGRAPH,
            offset_start=new_start,
            offset_end=new_start + len(new_sentence),
        ),
        quote=new_sentence,
    )
    assert (
        read_document_span(
            cas=cas,
            rights=rights,
            scope=scope,
            request=old_request,
            representation_ref=before.representation_ref,
            span=old_span,
        ).quote
        == old_sentence
    )
    with pytest.raises(SourceAccessRefusal, match="document_quote_mismatch"):
        read_document_span(
            cas=cas,
            rights=rights,
            scope=scope,
            request=new_request,
            representation_ref=after.representation_ref,
            span=old_span,
        )
    updated = read_document_span(
        cas=cas,
        rights=rights,
        scope=scope,
        request=new_request,
        representation_ref=after.representation_ref,
        span=new_span,
    )
    assert updated.quote == new_sentence
    assert updated.raw_sha256 == content_hash(new_body, prefix=True)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("pages", "reason"),
    [
        ((_cover,) * 25 + (_table,), "pdf_page_limit"),
        ((_cover, ()), "pdf_page_without_text"),
    ],
)
def test_successful_http_exposes_unusable_pdf_to_the_real_reader(
    tmp_path: Path, pages: tuple[tuple[tuple[str, int, int], ...], ...], reason: str
) -> None:
    data = _pdf(*pages)
    cas = FileSystemCAS(tmp_path / "cas")
    with _serve({"/limited.pdf": (data, "application/pdf", '"limited"')}) as url:
        capture = _capture(url=url + "/limited.pdf", cas=cas, tmp_path=tmp_path)
    assert capture.status == "limited"
    assert capture.representation.transport.status_code == 200
    assert capture.representation.format_error == reason
    assert capture.representation.normalized_ref is None
    assert cas.get_bytes(capture.representation.raw_ref) == data
    key, rights, holder, recipient, scope = _rights_fixture(tmp_path)
    request = _request(capture, purpose="research", audience="review", grant="limited")
    _grant(request, key=key, rights=rights, holder=holder, recipient=recipient)
    span = DocumentSpan(
        quote=_QUOTE,
        locator=FragmentLocator(
            anchor_kind=AnchorKind.TABLE,
            page_start=26,
            page_end=26,
            offset_start=0,
            offset_end=len(_QUOTE),
        ),
    )
    with pytest.raises(SourceAccessRefusal, match=reason):
        read_document_span(
            cas=cas,
            rights=rights,
            scope=scope,
            request=request,
            representation_ref=capture.representation_ref,
            span=span,
        )


@pytest.mark.integration
def test_host_profile_reads_page_186_and_replays_only_under_current_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PDF_TEXT_PAGE_LIMIT_ENV, "256")
    monkeypatch.setenv(PDF_TEXT_CHARACTER_LIMIT_ENV, "2000000")
    target_quote = "Page 186 allocation: 123.45"
    pages = [((f"Page {page} ordinary allocation", 72, 720),) for page in range(1, 187)]
    pages[185] = ((target_quote, 72, 720),)
    data = _pdf(*pages)
    cas = FileSystemCAS(tmp_path / "cas")
    responses = {
        "/long.pdf": (data, "application/pdf", '"long-v1"'),
        "/over-limit.pdf": (data, "application/pdf", '"over-limit-v1"'),
    }
    with _serve(responses) as url:
        capture = _capture(url=url + "/long.pdf", cas=cas, tmp_path=tmp_path)
        monkeypatch.setenv(PDF_TEXT_PAGE_LIMIT_ENV, "185")
        over_limit = _capture(url=url + "/over-limit.pdf", cas=cas, tmp_path=tmp_path)
    monkeypatch.setenv(PDF_TEXT_PAGE_LIMIT_ENV, "256")

    assert over_limit.status == "limited"
    assert over_limit.representation.format_error == "pdf_page_limit"
    assert over_limit.representation.normalized_ref is None
    assert capture.status == "complete"
    assert capture.representation.normalized_ref is not None
    normalized = load_core_json_artifact(cas, capture.representation.normalized_ref)
    assert normalized["schema_version"] == "2.0"
    assert normalized["algorithm"] == "pdf_text_layout_v2"
    assert normalized["page_limit"] == 256
    assert len(normalized["page_offsets"]) == 186
    assert normalized["page_offsets"][185]["page"] == 186

    span = _span(cas, capture, page=186, quote=target_quote)
    key, rights, holder, recipient, scope = _rights_fixture(tmp_path)
    request = _request(capture, purpose="research", audience="review", grant="page-186")
    with pytest.raises(SourceAccessRefusal, match="source_grant_unknown"):
        read_document_span(
            cas=cas,
            rights=rights,
            scope=scope,
            request=request,
            representation_ref=capture.representation_ref,
            span=span,
        )

    _grant(request, key=key, rights=rights, holder=holder, recipient=recipient)
    monkeypatch.setenv(PDF_TEXT_PAGE_LIMIT_ENV, "128")
    with pytest.raises(SourceAccessRefusal, match="pdf_resource_profile_disallowed"):
        read_document_span(
            cas=cas,
            rights=rights,
            scope=scope,
            request=request,
            representation_ref=capture.representation_ref,
            span=span,
        )

    monkeypatch.setenv(PDF_TEXT_PAGE_LIMIT_ENV, "256")
    opened = read_document_span(
        cas=cas,
        rights=rights,
        scope=scope,
        request=request,
        representation_ref=capture.representation_ref,
        span=span,
    )
    assert opened.quote == target_quote
    assert opened.locator.page_start == opened.locator.page_end == 186
    assert target_quote in opened.context


@pytest.mark.integration
def test_second_configured_document_keeps_its_history_after_a_successful_mime_swap(
    tmp_path: Path,
) -> None:
    sector_quote = "7 L per 20 meters"
    sector_body = _pdf(_cover, (("Metered loss", 72, 690), (sector_quote, 300, 690)))
    unsupported_mime = "application/x-polisyos-fixture"
    responses = {
        "/original": (_HTML, "text/html", '"original"'),
        "/metering": (sector_body, "application/pdf", '"meters-1"'),
    }
    cas = FileSystemCAS(tmp_path / "cas")
    config = tmp_path / "source-catalog.json"

    def capture_registered(name: str) -> DocumentCaptureResult:
        source = SourceSpec.model_validate(json.loads(config.read_text())[name])
        return capture_url_document(
            source,
            cas=cas,
            fact_log_root=tmp_path / "facts",
            timeout_s=6,
            user_agent="polisyos-l04-local",
            max_bytes=1_000_000,
            constraints=SearchConstraints(
                allow_private_networks=True,
                allowed_domains=["127.0.0.1"],
                allowed_content_types=["text/html", "application/pdf", unsupported_mime],
            ),
        )

    def url_source(url: str) -> dict[str, str]:
        return {
            "kind": "url",
            "canonical_url": url,
            "url": url,
            "license": "local acceptance fixture",
        }

    with _serve(responses) as url:
        sources = {"original": url_source(url + "/original")}
        config.write_text(json.dumps(sources))
        first = capture_registered("original")
        sources["metering"] = url_source(url + "/metering")
        config.write_text(json.dumps(sources))
        second = capture_registered("metering")
        assert current_document_ref(cas, sources["original"]["canonical_url"]) == (
            first.representation_ref
        )
        responses["/metering"] = (sector_body, unsupported_mime, '"meters-2"')
        changed = capture_registered("metering")

    assert first.status == second.status == "complete"
    assert changed.status == "limited"
    assert changed.representation.transport.status_code == 200
    assert changed.representation.transport.content_type == unsupported_mime
    assert changed.representation.format_error == "document_mime_unsupported"
    assert changed.representation.normalized_ref is None
    assert changed.representation.raw_ref.artifact_id == second.representation.raw_ref.artifact_id
    assert changed.representation_ref != second.representation_ref
    fresh = FileSystemCAS(tmp_path / "cas")
    assert fresh.get_bytes(changed.representation.raw_ref) == sector_body

    key, rights, holder, recipient, scope = _rights_fixture(tmp_path)
    selected = (
        (
            first,
            _request(first, purpose="research", audience="research-team", grant="original"),
            _span(fresh, first, page=None),
        ),
        (
            second,
            _request(second, purpose="statistics", audience="review-team", grant="meters-1"),
            _span(fresh, second, page=2, quote=sector_quote),
        ),
        (
            changed,
            _request(changed, purpose="statistics", audience="review-team", grant="meters-2"),
            _span(fresh, second, page=2, quote=sector_quote),
        ),
    )
    for _capture_result, request, _selection in selected:
        _grant(request, key=key, rights=rights, holder=holder, recipient=recipient)
    fresh_rights = SourceRightsJournal(
        tmp_path / "rights.sqlite3", holder_keys={holder: key.public_key().public_bytes_raw()}
    )
    opened = [
        read_document_span(
            cas=fresh,
            rights=fresh_rights,
            scope=scope,
            request=request,
            representation_ref=capture_result.representation_ref,
            span=selection,
        )
        for capture_result, request, selection in selected[:2]
    ]
    assert [value.quote for value in opened] == [_QUOTE, sector_quote]
    assert opened[1].locator.page_start == 2
    assert opened[1].raw_sha256 == content_hash(sector_body, prefix=True)
    with pytest.raises(SourceAccessRefusal, match="document_mime_unsupported") as refused:
        read_document_span(
            cas=fresh,
            rights=fresh_rights,
            scope=scope,
            request=selected[2][1],
            representation_ref=changed.representation_ref,
            span=selected[2][2],
        )
    (tmp_path / "document-receipt.json").write_text(
        json.dumps(
            {
                "catalog": sources,
                "historical_reads": [value.model_dump(mode="json") for value in opened],
                "held_representation": changed.model_dump(mode="json"),
                "reader_refusal": str(refused.value),
            },
            indent=2,
        )
        + "\n"
    )


@pytest.mark.integration
def test_native_slow_old_response_cannot_replace_a_completed_new_capture(tmp_path: Path) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    old = (_HTML, "text/html", '"slow-old"')
    new = (_HTML.replace(b"18 kg", b"23 kg"), "text/html", '"current-new"')
    responses = {"/revised": old}
    started, resume = Event(), Event()
    with _serve(responses, pause=('"slow-old"', started, resume)) as root:
        url = root + "/revised"
        with ThreadPoolExecutor(max_workers=1) as pool:
            slow = pool.submit(_capture, url=url, cas=cas, tmp_path=tmp_path)
            assert started.wait(timeout=4)
            responses["/revised"] = new
            try:
                completed = _capture(url=url, cas=cas, tmp_path=tmp_path)
            finally:
                resume.set()
            historical = slow.result(timeout=6)
        assert completed.publication == "current"
        assert historical.publication == "superseded"
        assert (
            current_document_ref(FileSystemCAS(tmp_path / "cas"), url)
            == completed.representation_ref
        )
        assert cas.get_bytes(historical.representation.raw_ref) == old[0]
        assert cas.get_bytes(completed.representation.raw_ref) == new[0]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("borrow_shared", [False, True])
async def test_stock_http_connector_releases_only_its_own_session(
    tmp_path: Path, borrow_shared: bool
) -> None:
    source = tmp_path / "catalog.json"
    body = b'{"success":true,"result":{"resources":[{"id":"sample","format":"CSV"}]}}'
    source.write_bytes(body)
    good = "/api/3/action/package_show?id=sample"
    invalid = "/api/3/action/package_show?id=invalid"
    waiting = "/api/3/action/package_show?id=waiting"
    responses = {
        good: (source.read_bytes(), "application/json", '"sample"'),
        invalid: (b'{"success":true,"result":{}}', "application/json", '"invalid"'),
        waiting: (source.read_bytes(), "application/json", '"waiting"'),
    }
    started, resume = Event(), Event()
    connector = CKANCatalogConnector()
    sessions: list[aiohttp.ClientSession] = []
    with _serve(responses, pause=('"waiting"', started, resume)) as host:
        config = ConnectionConfig(url=host, max_retries=1)
        async with aiohttp.ClientSession() as shared:
            borrowed = shared if borrow_shared else None

            async def fetch(name: str) -> int | None:
                async with connector.open_connection(config, session=borrowed) as handle:
                    sessions.append(await connector._get_session(handle))
                    result = await connector.fetch(handle, FetchRequest(dataset_id=name))
                    return result.row_count

            assert await fetch("sample") == 1
            with pytest.raises(FetchError, match="not found"):
                await fetch("invalid")
            cancelled = asyncio.create_task(fetch("waiting"))
            try:
                assert await asyncio.to_thread(started.wait, 4)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
            finally:
                resume.set()

            if borrow_shared:
                assert sessions == [shared, shared, shared]
                assert not shared.closed
                assert await fetch("sample") == 1
                async with shared.get(host + good) as response:
                    assert await response.read() == body
            else:
                assert len(set(sessions)) == 3
                assert all(session.closed for session in sessions)
            assert source.read_bytes() == body


@pytest.mark.integration
@pytest.mark.parametrize("status", [206, 304])
def test_partial_http_response_cannot_publish_a_document(tmp_path: Path, status: int) -> None:
    cas = FileSystemCAS(tmp_path / "cas")
    fixture = {"/partial": (_HTML if status == 206 else b"", "text/html", '"partial"')}
    with _serve(fixture, status=status) as host:
        url = host + "/partial"
        with pytest.raises(ScholarAcquireError):
            _capture(url=url, cas=cas, tmp_path=tmp_path)
        assert current_document_ref(cas, url) is None
