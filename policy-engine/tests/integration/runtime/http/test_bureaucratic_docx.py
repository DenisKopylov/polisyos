"""Read native editable drafts through the mounted, authenticated Runtime."""

from __future__ import annotations

import base64
import csv
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO, StringIO
from threading import Event
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from polisyos.core.artifacts import (
    ProducerInfo,
    PutOptions,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.runtime import (
    BureaucraticAuthorship,
    BureaucraticBlock,
    BureaucraticDocument,
    BureaucraticEpistemicSummary,
    BureaucraticTemplateRef,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.runtime.http.services.bureaucratic_docx import render_editable_policy_draft_docx
from polisyos.runtime.http.services.source_retirement import SourceDeliveryMarker
from tests._helpers.runtime_http import _with_fixture_authority_surface_packet
from tests.integration.runtime.http.test_policy_bundle_views import _TENANT, editions  # noqa: F401

_WORD = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
_SOURCE_BASE = "http://127.0.0.1:4197/evidence"
_CAVEAT = "Охоплено 20 із 100 заявників. Сільські громади поза охопленням."
_EXACT_QUOTATION = "Реєстр містить двадцять охоплених заявників."
_SCOPE = {"valid_at": "2026-12-03T12:00:00Z", "tx_at": "2026-12-03T12:05:00Z"}


def _issue_report_edition(writer, cell_id, basis, *, point, index, predecessor=None):
    table = StringIO(newline="")
    rows = csv.writer(table)
    rows.writerow(("household_id", "covered", "group", "baseline_usd", "candidate_usd"))
    for number in range(1, 101):
        if number <= 20:
            rows.writerow((number, "yes", "urban", "6", str(Decimal(point) / 20)))
        else:
            rows.writerow((number, "no", "rural", "", ""))
    measurements = table.getvalue().encode("utf-8")
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        payload = load_core_json_artifact(writer, basis)
        manifest = writer.get_manifest(basis)
        run = RunContext.start(
            store=writer,
            registry_bundle=build_default_registry_bundle(writer).bundle_ref,
            run_id=f"fiscal-pilot-report-edition-{index}",
            tenant_id=_TENANT,
            cell_id=cell_id,
        )
        payload["run_id"] = run.run_manifest.run_id
        source = writer.put_bytes(
            measurements,
            PutOptions(kind="tests.fiscal_report_measurements", media_type="text/csv"),
            return_selected_profile=True,
        )
        quotation = writer.put_bytes(
            _EXACT_QUOTATION.encode("utf-8"),
            PutOptions(
                kind="tests.fiscal_report_source_fragment",
                media_type="text/plain",
                inputs=[input_ref_from_artifact_ref(source, role="fiscal_report_measurements")],
            ),
            return_selected_profile=True,
        )
        payload["simulation_results"] = {
            "policy_cost": point,
            "metric_units": {"policy_cost": "USD"},
        }
        delta = point - 120
        payload["metric_validation_comparisons"] = [
            {
                "metric_id": "policy_cost",
                "baseline_value": 120,
                "candidate_value": point,
                "delta_value": delta,
                "metric_direction": "lower_is_better",
                "sample_size_effective": 20,
                "resampling_method": "bootstrap",
                "ci_low": delta - 4,
                "ci_high": delta + 4,
                "ci_level": 0.8,
            }
        ]
        payload["evidence_summary_blocks"] = [
            {
                "author": "citation",
                "content": _CAVEAT,
                "sources": [
                    {"ref": f"{_SOURCE_BASE}/edition-{index}-source.csv"},
                    {"ref": str(source.artifact_id)},
                ],
            },
            {
                "author": "citation",
                "content": _EXACT_QUOTATION,
                "sources": [{"ref": str(quotation.artifact_id), "language": "uk"}],
            },
        ]
        inputs = list(manifest.inputs)
        inputs.append(input_ref_from_artifact_ref(source, role="fiscal_report_measurements"))
        inputs.append(input_ref_from_artifact_ref(quotation, role="bound_origin_quotation"))
        if predecessor is not None:
            inputs.append(input_ref_from_artifact_ref(predecessor, role="predecessor"))
        packet = writer.put_json(
            _with_fixture_authority_surface_packet(payload, run_id=payload["run_id"]),
            PutOptions(
                kind=basis.kind,
                media_type=basis.media_type,
                schema=manifest.artifact_schema,
                producer=ProducerInfo(component="tests.local_fiscal_report", version="1.0"),
                inputs=inputs,
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        run.add_output(packet)
        run.add_output(source)
        run.add_output(quotation)
        run.finalize(status="completed")
    return packet, source, measurements, quotation


def _read_docx_parity(content, *, selected, point, delta, watermark, index, quotation):
    with ZipFile(BytesIO(content)) as archive:
        assert archive.testzip() is None
        assert "[Content_Types].xml" in archive.namelist()
        document = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
        header = ElementTree.fromstring(archive.read("word/header1.xml"))  # noqa: S314
        rels = ElementTree.fromstring(archive.read("word/_rels/document.xml.rels"))  # noqa: S314
    numbers = [
        [cell.text for cell in row.findall("./w:tc/w:p/w:r/w:t", _WORD)]
        for row in document.findall(".//w:tbl/w:tr", _WORD)
    ]
    text = [node.text for node in document.findall(".//w:t", _WORD)]
    assert [node.text for node in header.findall(".//w:t", _WORD)] == [watermark]
    assert f"{selected.artifact_id} / {selected.manifest_profile_sha256}" in text
    assert _CAVEAT in text
    paragraphs = [
        "".join(node.text or "" for node in paragraph.findall(".//w:t", _WORD))
        for paragraph in document.findall("./w:body/w:p", _WORD)
    ]
    quotation_index = paragraphs.index(_EXACT_QUOTATION)
    assert paragraphs[quotation_index + 1].endswith(
        f"{quotation.artifact_id} / {quotation.manifest_profile_sha256}"
    )
    assert "Напрям зміни: зменшення." in text
    assert "Ефективний розмір вибірки: 20." in text
    assert document.find(".//w:tblHeader", _WORD) is not None
    assert document.find(".//w:hyperlink", _WORD) is not None
    assert any(
        link.get("Target") == f"{_SOURCE_BASE}/edition-{index}-source.csv"
        for link in rels.iter(_REL)
    )
    assert [str(point), "USD", "—"] in [row[:3] for row in numbers]
    assert [str(delta), "USD", f"80% [{delta - 4} … {delta + 4}]"] in [row[:3] for row in numbers]


def _change_body(content, before, after):
    changed = BytesIO()
    with ZipFile(BytesIO(content)) as original, ZipFile(changed, "w", ZIP_DEFLATED) as output:
        for name in original.namelist():
            value = original.read(name)
            if name == "word/document.xml":
                assert before.encode() in value
                value = value.replace(before.encode(), after.encode(), 1)
            output.writestr(name, value)
    return changed.getvalue()


def test_editable_word_applies_declared_language_only_to_the_citation_run() -> None:
    cases = (
        ("Le relevé couvre vingt dossiers.", "citation", "fr"),
        ("Another citation has no valid language declaration.", "citation", "fr_CA"),
        ("This author note uses the document language.", "human", "fr"),
        ("A legacy quote without a declaration stays readable.", "citation", None),
    )
    bare_reference = "sha256:" + "a" * 64
    profile = "sha256:" + "b" * 64
    unbound_reference = "sha256:" + "c" * 64
    document = BureaucraticDocument(
        id="quote-language-review",
        packet_id="local-quote-language-packet",
        genre="expert_vysnovok",
        template=BureaucraticTemplateRef(
            id="test-template", version="1.0", genre="expert_vysnovok"
        ),
        title="Scope and findings",
        language="en",
        watermark="Draft",
        packet_hash="0" * 64,
        epistemic_summary=BureaucraticEpistemicSummary(
            evidence_filled=0.75, model_generated=0, operator_filled=0.25, imported=0
        ),
        blocks=[
            BureaucraticBlock(
                id=f"block-{index}",
                kind="paragraph",
                text=text,
                epistemic_origin="evidence_filled" if role == "citation" else "operator_filled",
                authorship=BureaucraticAuthorship(author_role=role),
                raw_source_refs=[bare_reference],
                metadata={
                    "citation_language": language,
                    "citation_source": {
                        "artifact_id": unbound_reference if index == 3 else bare_reference,
                        "kind": "tests.fiscal_report_source_fragment",
                        "media_type": "text/plain",
                        "manifest_profile_sha256": "unqualified" if index == 1 else profile,
                    },
                },
            )
            for index, (text, role, language) in enumerate(cases)
        ],
    )

    editable = render_editable_policy_draft_docx(document)
    with ZipFile(BytesIO(base64.b64decode(editable.content_base64, validate=True))) as archive:
        body = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
        styles = ElementTree.fromstring(archive.read("word/styles.xml"))  # noqa: S314
        header = ElementTree.fromstring(archive.read("word/header1.xml"))  # noqa: S314

    language_value = f"{{{_WORD['w']}}}val"
    default = styles.find("./w:docDefaults/w:rPrDefault/w:rPr/w:lang", _WORD)
    assert default is not None and default.get(language_value) == "en"
    assert header.find(".//w:lang", _WORD) is None
    runs = {
        run.findtext("./w:t", namespaces=_WORD): run.find("./w:rPr/w:lang", _WORD)
        for run in body.findall(".//w:r", _WORD)
    }
    assert all(text in runs for text, _, _ in cases)
    explicit = {text: lang.get(language_value) for text, lang in runs.items() if lang is not None}
    assert explicit == {cases[0][0]: "fr"}
    source_lines = [
        node.text
        for node in body.findall(".//w:t", _WORD)
        if (node.text or "").startswith("Source ")
    ]
    assert source_lines == [
        f"Source {bare_reference} / {profile}",
        *[f"Source {bare_reference}"] * 3,
    ]


def test_editable_word_localizes_document_facts_and_preserves_raw_status_metadata() -> None:
    document = BureaucraticDocument(
        id="status-language-control",
        packet_id="local-packet",
        genre="expert_vysnovok",
        jurisdiction="ua",
        template=BureaucraticTemplateRef(
            id="test-template",
            version="1.0",
            genre="expert_vysnovok",
            jurisdiction="ua",
            locale="uk-UA",
            legal_review_status="pending_external_review",
        ),
        status="draft",
        title="Decision materials",
        language="en",
        watermark="Draft",
        packet_hash="0" * 64,
    )
    editable = render_editable_policy_draft_docx(document)
    with ZipFile(BytesIO(base64.b64decode(editable.content_base64, validate=True))) as archive:
        body = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
        custom = ElementTree.fromstring(archive.read("docProps/custom.xml"))  # noqa: S314

    body_text = [node.text or "" for node in body.findall(".//w:t", _WORD)]
    custom_namespace = "{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}"
    value_namespace = "{http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes}"
    raw_properties = {
        item.attrib["name"]: item.findtext(f"{value_namespace}lpwstr")
        for item in custom.findall(f"{custom_namespace}property")
    }

    assert "Document status: Draft" in body_text
    assert "Template review status: Awaiting external review" in body_text
    assert "Document language: English" in body_text
    assert "Template language: Ukrainian (Ukraine)" in body_text
    assert "Jurisdiction: Ukraine" in body_text
    assert "pending_external_review" not in body_text
    assert raw_properties["PolicyOSDocumentStatus"] == "draft"
    assert raw_properties["PolicyOSSourceManifestProfileStatus"] == "not_established"
    assert "Manifest profile checksum: Not established" in body_text
    assert raw_properties["PolicyOSTemplateReviewStatus"] == "pending_external_review"
    assert raw_properties["PolicyOSDocumentLanguage"] == "en"
    assert raw_properties["PolicyOSTemplateLocale"] == "uk-UA"
    assert raw_properties["PolicyOSJurisdiction"] == "ua"

    approved_template = document.template.model_copy(update={"legal_review_status": "approved"})
    approved_document = document.model_copy(update={"template": approved_template})
    approved = render_editable_policy_draft_docx(approved_document)
    with ZipFile(BytesIO(base64.b64decode(approved.content_base64, validate=True))) as archive:
        approved_body = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
    approved_text = [node.text or "" for node in approved_body.findall(".//w:t", _WORD)]
    assert "Document status: Draft" in approved_text
    assert "Template review status: Template approved" in approved_text


def test_authorized_editable_draft_preserves_exact_editions_and_material_cells(
    editions,  # noqa: F811 - Imported pytest fixture.
    tmp_path,
    monkeypatch,
) -> None:
    client, writer, cell_id, credentials, change_recipient, (_, limited) = editions
    original = _issue_report_edition(writer, cell_id, limited.packet, point=100, index=1)
    first = original[0]
    revision = _issue_report_edition(
        writer, cell_id, limited.packet, point=104, index=2, predecessor=first
    )
    second = revision[0]
    assert first.artifact_id != second.artifact_id
    assert original[3].artifact_id == revision[3].artifact_id
    assert original[3].manifest_profile_sha256 != revision[3].manifest_profile_sha256
    run_index = client.app.state.runtime_api_ctx.run_index
    run_index.refresh(force=True)
    for exported in (first, second):
        assert run_index.get_artifact_tenants(str(exported.artifact_id)) == {_TENANT}
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        assert (
            input_ref_from_artifact_ref(first, role="predecessor")
            in writer.get_manifest(second).inputs
        )

    for index, ((ref, source_ref, measurements, quotation), point) in enumerate(
        ((original, 100), (revision, 104)), start=1
    ):
        path = f"/api/v1/artifacts/{ref.artifact_id}/render"
        request = {
            "genre": "expert_vysnovok",
            "manifest_profile_sha256": ref.manifest_profile_sha256,
            "temporal_scope": _SCOPE,
            "include_editable_docx": True,
        }
        manifest = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            headers=credentials("reviewer"),
        )
        assert manifest.status_code in {200, 403}, manifest.text
        if manifest.status_code == 200:
            assert (
                manifest.json()["artifact"]["manifest_profile_sha256"]
                == ref.manifest_profile_sha256
            )
        response = client.post(path, json=request, headers=credentials("reviewer"))
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        result = response.json()
        source = result["document"]
        file = result["editable_docx"]
        assert file["filename"].endswith(".docx")
        assert file["content_type"] == (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        content = base64.b64decode(file["content_base64"], validate=True)
        assert len(content) == file["byte_size"]
        assert f"sha256:{hashlib.sha256(content).hexdigest()}" == file["content_sha256"]
        assert source["temporal_scope"]["valid_at"] == _SCOPE["valid_at"]
        assert source["temporal_scope"]["tx_at"] == _SCOPE["tx_at"]
        assert source["metadata"]["source_manifest_profile_sha256"] == ref.manifest_profile_sha256
        citation = next(
            block for block in source["blocks"] if block.get("text") == _EXACT_QUOTATION
        )
        assert citation["metadata"]["citation_source"] == quotation.model_dump(mode="json")
        delta = point - 120
        expected = {
            "selected": ref,
            "point": point,
            "delta": delta,
            "watermark": source["metadata"]["draft_notice"],
            "index": index,
            "quotation": quotation,
        }
        _read_docx_parity(content, **expected)

        (tmp_path / f"edition-{index}.docx").write_bytes(content)
        (tmp_path / f"edition-{index}.json").write_text(
            json.dumps(source, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (tmp_path / f"edition-{index}-source.csv").write_bytes(measurements)
        (tmp_path / f"edition-{index}-source-ref.json").write_text(
            source_ref.model_dump_json(), encoding="utf-8"
        )
        role_view = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/policy-view",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            headers=credentials("reviewer"),
        )
        assert role_view.status_code == 200, role_view.text
        assert role_view.json()["selected_packet"] == ref.model_dump(mode="json")
        (tmp_path / f"edition-{index}-routes.json").write_text(
            json.dumps(
                {
                    "reviewer_exact_role_view": role_view.status_code,
                    "reviewer_raw_manifest": manifest.status_code,
                    "reviewer_editable_draft": response.status_code,
                }
            ),
            encoding="utf-8",
        )
        for label, before, after in (
            ("currency", ">USD<", ">EUR<"),
            ("sign", f">{delta}<", f">{-delta}<"),
            ("caveat", _CAVEAT, " "),
            ("quotation-profile", str(quotation.manifest_profile_sha256), "sha256:" + "f" * 64),
        ):
            altered = _change_body(content, before, after)
            with pytest.raises(AssertionError):
                _read_docx_parity(altered, **expected)
            if index == 1:
                (tmp_path / f"changed-{label}.docx").write_bytes(altered)

        prior = client.post(
            path, json={**request, "include_editable_docx": False}, headers=credentials("reviewer")
        )
        assert prior.status_code == 200, prior.text
        assert set(prior.json()) == {"meta", "document"}
        mismatch = client.post(
            path,
            params={
                "export_projection_hash": response.headers["X-PolicyOS-Export-Projection-Hash"]
            },
            json={**request, "include_editable_docx": False},
            headers=credentials("reviewer"),
        )
        assert mismatch.status_code == 409
        assert "editable_docx" not in mismatch.json()

        for recipient in ("reader", "machine"):
            refused = client.post(path, json=request, headers=credentials(recipient))
            assert refused.status_code == 403, refused.text
            assert "editable_docx" not in refused.json()
            assert file["content_sha256"] not in refused.text

    ready, resume = Event(), Event()
    original_egress = SourceDeliveryMarker.admit_egress
    selected_identity = artifact_ref_identity_key(second)

    def wait_for_recipient_change(marker, stack):
        if any(artifact_ref_identity_key(ref) == selected_identity for ref in marker.selected_refs):
            ready.set()
            assert resume.wait(10)
        return original_egress(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", wait_for_recipient_change)
    editor = credentials("reviewer")
    with ThreadPoolExecutor(max_workers=1) as worker:
        response_future = worker.submit(client.post, path, json=request, headers=editor)
        try:
            if not ready.wait(10):
                early = response_future.result(timeout=1)
                pytest.fail(
                    f"Draft did not reach the recipient fence ({early.status_code}, "
                    f"{early.json().get('code', 'no problem code')})"
                )
            change_recipient("reviewer", "reader", revision=2)
        finally:
            resume.set()
        denied = response_future.result(timeout=15)
    assert denied.status_code == 403, denied.text
    assert denied.headers["Cache-Control"] == "no-store"
    assert "editable_docx" not in denied.json()
    assert file["content_sha256"] not in denied.text
