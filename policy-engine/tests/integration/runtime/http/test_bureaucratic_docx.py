"""Read native editable drafts through the mounted, authenticated Runtime."""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlencode
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from polisyos.core.artifacts import (
    ProducerInfo,
    PutOptions,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.decision_validity import (
    DecisionBasisSection,
    DecisionDependencyEvent,
    DecisionDependencyKind,
    DecisionDependencyRef,
    DecisionTriggerType,
    DecisionValidityEnvelope,
    DecisionValidityEvaluation,
    DecisionValidityStatus,
)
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
from polisyos.runtime.http.permissions import RuntimePermission
from polisyos.runtime.http.resource_binding import (
    BindingAuthority,
    authorization_resource_digest_inputs,
)
from polisyos.runtime.http.services.bureaucratic_docx import render_editable_policy_draft_docx
from polisyos.runtime.http.services.organization_appointments import (
    OrganizationAppointment,
    OrganizationAppointmentBook,
    OrganizationMandateAction,
    SignedOrganizationAppointment,
)
from polisyos.runtime.http.services.organization_authority import OrganizationPrincipal
from polisyos.runtime.http.services.source_retirement import SourceDeliveryMarker
from polisyos.scientist import DecisionValidityService
from tests._helpers.organization_mandates import mandate_trust, with_delegation
from tests._helpers.runtime_http import _with_fixture_authority_surface_packet
from tests.integration.runtime.http.test_policy_bundle_views import (
    _AUDIENCE,
    _ISSUER,
    _KEY_ID,
    _TENANT,
)  # noqa: F401
from tests.integration.runtime.http.test_policy_bundle_views import (
    editions as editions,
)

_WORD = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
_SOURCE_BASE = "http://127.0.0.1:4197/evidence"
_CAVEAT = "Охоплено 20 із 100 заявників. Сільські громади поза охопленням."
_EXACT_QUOTATION = "Реєстр містить двадцять охоплених заявників."
_SCOPE = {"valid_at": "2026-12-03T12:00:00Z", "tx_at": "2026-12-03T12:05:00Z"}


def _json_bytes(payload: object) -> bytes:
    """Serialize exact request bytes used by the appointment digest and HTTP client."""
    return json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _exact_render_action(
    packet_ref, *, body: bytes, query: bytes = b""
) -> OrganizationMandateAction:
    """Build the exact route-bound render action from the request bytes and artifact ID."""

    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    resource_kind = "runtime.artifact.bureaucratic_render"
    authority = BindingAuthority.OWNERSHIP_VERIFIED
    payload = authorization_resource_digest_inputs(
        permission=RuntimePermission.ARTIFACTS_RENDER.value,
        resource_kind=resource_kind,
        authority=authority.value,
        tenant_id=_TENANT,
        body_sha256=digest(body),
        query_sha256=digest(query),
        selectors=(("artifact_id", json.dumps(str(packet_ref.artifact_id))),),
        resolved_context=None,
    )
    resource_digest = digest(_json_bytes(payload))
    return OrganizationMandateAction(
        permission=RuntimePermission.ARTIFACTS_RENDER,
        effect="allow",
        resource_kind=f"{resource_kind}.{authority.value}",
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{resource_digest}",
    )


class _SignedRenderAppointments:
    """Issue independent, exact-resource mandates for one local integration app."""

    def __init__(
        self,
        directory,
        *,
        cell_id: str,
        actions: tuple[OrganizationMandateAction, ...],
    ) -> None:
        self.directory = directory
        self.cell_id = cell_id
        self.actions = actions
        self.institutional_issuer = "local-bureaucratic-office"
        self.independent_verifier = "independent-local-bureaucratic-clerk"
        self.issuer_key = Ed25519PrivateKey.generate()
        self.verifier_key = Ed25519PrivateKey.generate()
        self.trust = mandate_trust(
            tenant_id=_TENANT,
            cell_id=self.cell_id,
            institutional_issuer=self.institutional_issuer,
            issuer_key=self.issuer_key.public_key().public_bytes_raw().hex(),
            independent_verifier=self.independent_verifier,
            verifier_key=self.verifier_key.public_key().public_bytes_raw().hex(),
            actions=self.actions,
        )
        self.book = OrganizationAppointmentBook(self.directory, (self.trust,))
        self.directory.appointments = self.book

    def extend(self, actions: tuple[OrganizationMandateAction, ...]) -> None:
        """Install a same-key trust superset before issuing new exact actions."""
        self.actions = (*self.actions, *actions)
        self.trust = mandate_trust(
            tenant_id=_TENANT,
            cell_id=self.cell_id,
            institutional_issuer=self.institutional_issuer,
            issuer_key=self.issuer_key.public_key().public_bytes_raw().hex(),
            independent_verifier=self.independent_verifier,
            verifier_key=self.verifier_key.public_key().public_bytes_raw().hex(),
            actions=self.actions,
        )
        self.book = OrganizationAppointmentBook(self.directory, (self.trust,))
        self.directory.appointments = self.book

    def issue(self, subject: str, action: OrganizationMandateAction, *, revision: int = 1) -> None:
        """Persist one independently verified exact-resource appointment."""
        assert action in self.actions
        principal = OrganizationPrincipal(
            issuer=_ISSUER,
            audience=_AUDIENCE,
            subject=subject,
            tenant_id=_TENANT,
            cell_id=self.cell_id,
        )
        suffix = hashlib.sha256(action.resource_id.encode("utf-8")).hexdigest()[:20]
        fragment = f"Permit {action.permission.value} on exact resource {action.resource_id}."
        source_document = f"Local signed render mandate {suffix}.\n{fragment}\n"
        now = datetime.now(UTC)
        order = OrganizationAppointment(
            schema_version="polisyos.organization.appointment.v2",
            appointment_id=f"bureaucratic-render-{suffix}",
            revision=revision,
            institutional_issuer=self.institutional_issuer,
            principal=principal,
            source_id=f"bureaucratic-render-source-{suffix}",
            source_document_sha256=hashlib.sha256(source_document.encode("utf-8")).hexdigest(),
            first_line=2,
            last_line=2,
            selected_fragment=fragment,
            delegation_ref=None,
            actions=(action,),
            issued_at=now - timedelta(minutes=2),
            effective_at=now - timedelta(minutes=1),
            expires_at=now + timedelta(hours=1),
        )
        order = with_delegation(
            self.directory,
            self.trust,
            self.issuer_key,
            self.verifier_key,
            order,
        )
        signed = SignedOrganizationAppointment(
            appointment=order,
            issuer_signature=self.issuer_key.sign(order.signature_payload()).hex(),
            verification_signature=self.verifier_key.sign(
                order.verification_payload(self.trust.independent_verifier)
            ).hex(),
        )
        record = self.book.record(signed, source_document=source_document)
        assert record.outcome == "verified", record.reason


def _exact_bureaucratic_draft_action(
    packet_ref, *, body: bytes = b"", query: bytes = b"", draft_ref=None
):
    """Bind one exact saved-draft request to its source, version and HTTP bytes."""

    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    resource_kind = "runtime.artifact_bureaucratic_draft"
    authority = BindingAuthority.OWNERSHIP_VERIFIED
    if draft_ref is None:
        selectors = (
            ("packet_id", json.dumps(str(packet_ref.artifact_id))),
            (
                "source_manifest_profile_sha256",
                json.dumps(packet_ref.manifest_profile_sha256),
            ),
        )
    else:
        selectors = (
            ("draft_id", json.dumps(str(draft_ref["artifact_id"]))),
            ("source_packet_id", json.dumps(str(packet_ref.artifact_id))),
            (
                "draft_manifest_profile_sha256",
                json.dumps(draft_ref["manifest_profile_sha256"]),
            ),
            (
                "source_manifest_profile_sha256",
                json.dumps(packet_ref.manifest_profile_sha256),
            ),
        )
    payload = authorization_resource_digest_inputs(
        permission=RuntimePermission.ARTIFACTS_RENDER.value,
        resource_kind=resource_kind,
        authority=authority.value,
        tenant_id=_TENANT,
        body_sha256=digest(body),
        query_sha256=digest(query),
        selectors=selectors,
        resolved_context=None,
    )
    resource_digest = digest(_json_bytes(payload))
    return OrganizationMandateAction(
        permission=RuntimePermission.ARTIFACTS_RENDER,
        effect="allow",
        resource_kind=f"{resource_kind}.{authority.value}",
        resource_id=f"urn:polisyos:runtime-authorization-resource:v1:{resource_digest}",
    )


def _issue_publication_authorized_test_packet(writer, cell_id: str):
    """Write a small decision packet under the local test issuer's explicit boundary."""
    boundary = {
        "boundary_id": "boundary-local-bureaucratic-export-test",
        "authoritative_for": ["publication"],
        "may_not_use_for": ["claim_authority", "policy_recommendation"],
        "source_authority": "local-bureaucratic-office",
        "posture": "controlled_test_issuer",
        "rule_version_refs": ["policyos.test.bureaucratic_draft_export.v1"],
        "evidence_kind": "measurement",
        "decision_grade": "decision_admissible",
        "known_limits": [
            "Synthetic local integration input. It establishes no real policy or legal claim."
        ],
    }
    run_id = f"bureaucratic-draft-export-{cell_id}"
    payload = {
        "schema_version": "3.4",
        "run_id": run_id,
        "simulation_results": {
            "policy_cost": 123,
            "metric_units": {"policy_cost": "USD"},
        },
        "governance": {"verdict": "review_required", "issues": [], "notes": []},
        "authority_result": "authority",
        "legacy_path_disposition": "authority_path",
        "authority_boundary": boundary,
    }
    with tenant_scope(None, tenant_id=_TENANT, cell_id=cell_id):
        run = RunContext.start(
            store=writer,
            registry_bundle=build_default_registry_bundle(writer).bundle_ref,
            run_id=run_id,
            tenant_id=_TENANT,
            cell_id=cell_id,
        )
        source_ref = writer.put_json(
            payload,
            PutOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
                producer=ProducerInfo(
                    component="tests.local_bureaucratic_export_authority",
                    version="1.0.0",
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=True),
            return_selected_profile=True,
        )
        run.add_output(source_ref)
        run.finalize(status="completed")
    return source_ref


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
    planned_actions: list[OrganizationMandateAction] = []
    for ref in (first, second):
        render_request = {
            "genre": "expert_vysnovok",
            "jurisdiction": "ua",
            "language": "uk",
            "manifest_profile_sha256": ref.manifest_profile_sha256,
            "temporal_scope": _SCOPE,
            "include_editable_docx": True,
        }
        render_body = _json_bytes(render_request)
        prior_body = _json_bytes({**render_request, "include_editable_docx": False})
        planned_actions.extend(
            (
                _exact_render_action(ref, body=render_body),
                _exact_render_action(ref, body=prior_body),
            )
        )
    appointments = _SignedRenderAppointments(
        client.app.state.runtime_organization_authority,
        cell_id=cell_id,
        actions=tuple(planned_actions),
    )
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
            "jurisdiction": "ua",
            "language": "uk",
            "manifest_profile_sha256": ref.manifest_profile_sha256,
            "temporal_scope": _SCOPE,
            "include_editable_docx": True,
        }
        change_recipient("reader", "reader", revision=2)
        reader_view = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/policy-view",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            headers=credentials("reader"),
        )
        assert reader_view.status_code == 200, reader_view.text
        assert reader_view.json()["audience"] == "reader"
        reader_save = client.post(
            f"/api/v1/artifacts/{ref.artifact_id}/drafts",
            json={
                "genre": "expert_vysnovok",
                "manifest_profile_sha256": ref.manifest_profile_sha256,
                "language": "uk",
                "authored_at": "2026-12-23T12:00:00Z",
                "edit": {
                    "block_id": "operator_note",
                    "field": "text",
                    "base_sha256": "sha256:" + hashlib.sha256(b"").hexdigest(),
                    "text": "Недостатньо повноважень для збереження.",
                    "language": "uk",
                },
            },
            headers=credentials("reader"),
        )
        assert reader_save.status_code == 403, reader_save.text
        assert reader_save.json()["code"] == "organization_appointment_not_current"
        assert not {
            "document",
            "editable_docx",
            "content",
            "content_base64",
        }.intersection(reader_save.json())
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
        request_body = _json_bytes(request)
        render_action = _exact_render_action(ref, body=request_body)
        appointments.issue("reviewer", render_action)
        response = client.post(
            path,
            content=request_body,
            headers={**credentials("reviewer"), "Content-Type": "application/json"},
        )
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

        prior_request = {**request, "include_editable_docx": False}
        prior_body = _json_bytes(prior_request)
        appointments.issue("reviewer", _exact_render_action(ref, body=prior_body))
        prior = client.post(
            path,
            content=prior_body,
            headers={**credentials("reviewer"), "Content-Type": "application/json"},
        )
        assert prior.status_code == 200, prior.text
        assert set(prior.json()) == {"meta", "document", "editable_paths"}
        assert prior.json()["editable_paths"] == response.json()["editable_paths"]
        mismatch_params = {
            "export_projection_hash": response.headers["X-PolicyOS-Export-Projection-Hash"]
        }
        mismatch_query = urlencode(mismatch_params).encode("ascii")
        mismatch_action = _exact_render_action(ref, body=prior_body, query=mismatch_query)
        appointments.extend((mismatch_action,))
        appointments.issue(
            "reviewer",
            mismatch_action,
        )
        mismatch = client.post(
            path,
            params=mismatch_params,
            content=prior_body,
            headers={**credentials("reviewer"), "Content-Type": "application/json"},
        )
        assert mismatch.status_code == 409
        assert "editable_docx" not in mismatch.json()

        for recipient in ("reader", "machine"):
            refused = client.post(
                path,
                content=request_body,
                headers={**credentials(recipient), "Content-Type": "application/json"},
            )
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
    egress_action = _exact_render_action(second, body=_json_bytes(request))
    appointment_book = appointments.directory.appointments
    reviewer_subject = OrganizationPrincipal(
        issuer=_ISSUER,
        audience=_AUDIENCE,
        subject="reviewer",
        tenant_id=_TENANT,
        cell_id=cell_id,
    ).effective_subject
    admitted = appointment_book.decide(
        _TENANT,
        cell_id,
        reviewer_subject,
        RuntimePermission.ARTIFACTS_RENDER,
        resource_kind=egress_action.resource_kind,
        resource_id=egress_action.resource_id,
    )
    assert admitted is not None
    assert admitted.status == "allowed"
    confirmed = appointment_book.confirmed_action_refs(
        _TENANT,
        cell_id,
        reviewer_subject,
        RuntimePermission.ARTIFACTS_RENDER,
        resource_kind=egress_action.resource_kind,
        resource_id=egress_action.resource_id,
        decision=admitted,
    )
    assert confirmed
    with ThreadPoolExecutor(max_workers=1) as worker:
        response_future = worker.submit(
            client.post,
            path,
            content=_json_bytes(request),
            headers={**editor, "Content-Type": "application/json"},
        )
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
    assert denied.json()["code"] == "source_delivery_right_not_current"
    assert denied.headers["Cache-Control"] == "no-store"
    assert "editable_docx" not in denied.json()
    assert file["content_sha256"] not in denied.text
    current = appointments.directory.appointments.decide(
        _TENANT,
        cell_id,
        reviewer_subject,
        RuntimePermission.ARTIFACTS_RENDER,
        resource_kind=egress_action.resource_kind,
        resource_id=egress_action.resource_id,
    )
    assert current is not None
    assert current.status == "allowed"
    assert current.reason == "organization_appointment_verified"
    assert current.records
    current_confirmed = appointment_book.confirmed_action_refs(
        _TENANT,
        cell_id,
        reviewer_subject,
        RuntimePermission.ARTIFACTS_RENDER,
        resource_kind=egress_action.resource_kind,
        resource_id=egress_action.resource_id,
        decision=current,
    )
    assert current_confirmed == confirmed


def test_saved_draft_exports_exact_authorized_packet_and_denies_after_role_change(
    editions,  # noqa: F811 - Imported pytest fixture.
    monkeypatch,
) -> None:
    client, writer, cell_id, credentials, change_recipient, _cases = editions
    packet_ref = _issue_publication_authorized_test_packet(writer, cell_id)
    assert packet_ref.kind == "scientist.decision_packet"
    assert packet_ref.manifest_profile_sha256

    authored_text = "Review the synthetic draft before any external action."
    save_request = {
        "genre": "expert_vysnovok",
        "manifest_profile_sha256": packet_ref.manifest_profile_sha256,
        "language": "en",
        "authored_at": "2026-12-24T10:00:00Z",
        "edit": {
            "block_id": "operator_note",
            "field": "text",
            "base_sha256": "sha256:" + hashlib.sha256(b"").hexdigest(),
            "text": authored_text,
            "language": "en",
        },
    }
    save_body = _json_bytes(save_request)
    save_action = _exact_bureaucratic_draft_action(packet_ref, body=save_body)
    appointment_book = client.app.state.runtime_organization_authority
    appointments = _SignedRenderAppointments(
        appointment_book,
        cell_id=cell_id,
        actions=(save_action,),
    )
    appointments.issue("reviewer", save_action)

    saved = client.post(
        f"/api/v1/artifacts/{packet_ref.artifact_id}/drafts",
        content=save_body,
        headers={**credentials("reviewer"), "Content-Type": "application/json"},
    )
    assert saved.status_code == 201, saved.text
    assert saved.headers["Cache-Control"] == "no-store"
    draft_ref = saved.json()["draft_ref"]
    assert saved.json()["source_ref"] == packet_ref.model_dump(mode="json")
    assert saved.json()["actor_role"] == "analyst"
    assert saved.json()["currentness"] == "current"
    assert saved.json()["document"]["status"] == "draft"

    draft_profile = draft_ref["manifest_profile_sha256"]
    read_query = urlencode({"manifest_profile_sha256": draft_profile}).encode("ascii")
    html_params = {"manifest_profile_sha256": draft_profile, "format": "html"}
    docx_params = {"manifest_profile_sha256": draft_profile, "format": "docx"}
    read_action = _exact_bureaucratic_draft_action(
        packet_ref, query=read_query, draft_ref=draft_ref
    )
    html_action = _exact_bureaucratic_draft_action(
        packet_ref,
        query=urlencode(html_params).encode("ascii"),
        draft_ref=draft_ref,
    )
    docx_action = _exact_bureaucratic_draft_action(
        packet_ref,
        query=urlencode(docx_params).encode("ascii"),
        draft_ref=draft_ref,
    )
    for action in (read_action, html_action, docx_action):
        appointments.extend((action,))
        appointments.issue("reviewer", action)

    read = client.get(
        f"/api/v1/artifacts/{packet_ref.artifact_id}/drafts/{draft_ref['artifact_id']}",
        params={"manifest_profile_sha256": draft_profile},
        headers=credentials("reviewer"),
    )
    assert read.status_code == 200, read.text
    assert read.json()["draft_ref"] == draft_ref
    assert read.json()["document"] == saved.json()["document"]
    assert read.json()["currentness"] == "current"

    export_path = (
        f"/api/v1/artifacts/{packet_ref.artifact_id}/drafts/{draft_ref['artifact_id']}/export"
    )
    html = client.get(export_path, params=html_params, headers=credentials("reviewer"))
    assert html.status_code == 200, html.text
    html_result = html.json()
    html_bytes = html_result["content"].encode("utf-8")
    assert html_result["draft_ref"] == draft_ref
    assert html_result["draft_version"] == 1
    assert html_result["source_ref"] == packet_ref.model_dump(mode="json")
    assert html_result["currentness"] == "current"
    assert html_result["content_base64"] is None
    assert html_result["byte_size"] == len(html_bytes)
    assert html_result["content_sha256"] == "sha256:" + hashlib.sha256(html_bytes).hexdigest()
    assert authored_text in html_result["content"]

    docx = client.get(export_path, params=docx_params, headers=credentials("reviewer"))
    assert docx.status_code == 200, docx.text
    docx_result = docx.json()
    docx_bytes = base64.b64decode(docx_result["content_base64"], validate=True)
    assert docx_result["draft_ref"] == draft_ref
    assert docx_result["draft_version"] == 1
    assert docx_result["source_ref"] == packet_ref.model_dump(mode="json")
    assert docx_result["currentness"] == "current"
    assert docx_result["content"] is None
    assert docx_result["byte_size"] == len(docx_bytes)
    assert docx_result["content_sha256"] == "sha256:" + hashlib.sha256(docx_bytes).hexdigest()
    assert docx_bytes.startswith(b"PK")
    with ZipFile(BytesIO(docx_bytes)) as archive:
        document = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
    assert authored_text in [node.text or "" for node in document.findall(".//w:t", _WORD)]

    selected_identity = artifact_ref_identity_key(packet_ref)
    ready, resume = Event(), Event()
    original_egress = SourceDeliveryMarker.admit_egress

    def wait_for_source_recipient_change(marker, stack):
        if any(artifact_ref_identity_key(ref) == selected_identity for ref in marker.selected_refs):
            ready.set()
            assert resume.wait(10)
        return original_egress(marker, stack)

    monkeypatch.setattr(SourceDeliveryMarker, "admit_egress", wait_for_source_recipient_change)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(
            client.get,
            export_path,
            params=html_params,
            headers=credentials("reviewer"),
        )
        try:
            if not ready.wait(10):
                early = pending.result(timeout=1)
                pytest.fail(
                    f"Saved draft missed the recipient fence "
                    f"({early.status_code}, {early.json().get('code', 'no problem code')})"
                )
            change_recipient("reviewer", "reader", revision=2)
        finally:
            resume.set()
        denied = pending.result(timeout=15)
    assert denied.status_code == 403, denied.text
    assert denied.json()["code"] == "source_delivery_right_not_current"
    assert denied.headers["Cache-Control"] == "no-store"
    assert {"content", "content_base64", "filename"}.isdisjoint(denied.json())
    assert html_result["content_sha256"] not in denied.text


def test_saved_decision_draft_reopens_after_runtime_restart_and_staleness(
    tmp_path,
    editions,  # noqa: F811 - Imported pytest fixture.
) -> None:
    """A fresh Runtime instance reopens the same draft over shared fixture owners."""
    client, writer, cell_id, credentials, _change_recipient, _editions = editions
    packet_ref = _issue_publication_authorized_test_packet(writer, cell_id)
    dependency_key = f"test:data-snapshot:{packet_ref.artifact_id}"
    validity_envelope = DecisionValidityEnvelope(
        decision_lineage_key=f"test:saved-draft:{packet_ref.artifact_id}",
        policy_fingerprint="test:saved-draft-source-v1",
        data_basis=DecisionBasisSection(
            dependencies=[
                DecisionDependencyRef(
                    kind=DecisionDependencyKind.DATA_SNAPSHOT,
                    key=dependency_key,
                )
            ]
        ),
    )
    validity_owner = DecisionValidityService(writer)
    validity_owner.register_decision_packet(
        packet_ref=str(packet_ref.artifact_id),
        selected_packet_ref=packet_ref,
        envelope=validity_envelope,
        baseline=DecisionValidityEvaluation(
            decision_lineage_key=validity_envelope.decision_lineage_key,
            status=DecisionValidityStatus.ACTIVE,
        ),
    )
    authored_text = "Reopen this saved decision after the Runtime restarts."
    save_request = {
        "genre": "expert_vysnovok",
        "manifest_profile_sha256": packet_ref.manifest_profile_sha256,
        "language": "en",
        "authored_at": "2026-12-24T10:00:00Z",
        "edit": {
            "block_id": "operator_note",
            "field": "text",
            "base_sha256": "sha256:" + hashlib.sha256(b"").hexdigest(),
            "text": authored_text,
            "language": "en",
        },
    }
    save_body = _json_bytes(save_request)
    appointment_book = client.app.state.runtime_organization_authority
    appointments = _SignedRenderAppointments(
        appointment_book,
        cell_id=cell_id,
        actions=(_exact_bureaucratic_draft_action(packet_ref, body=save_body),),
    )
    save_action = appointments.actions[0]
    appointments.issue("reviewer", save_action)
    saved = client.post(
        f"/api/v1/artifacts/{packet_ref.artifact_id}/drafts",
        content=save_body,
        headers={**credentials("reviewer"), "Content-Type": "application/json"},
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["currentness"] == "current"
    draft_ref = saved.json()["draft_ref"]
    draft_profile = draft_ref["manifest_profile_sha256"]

    read_params = {"manifest_profile_sha256": draft_profile}
    html_params = {**read_params, "format": "html"}
    docx_params = {**read_params, "format": "docx"}
    read_action = _exact_bureaucratic_draft_action(
        packet_ref, query=urlencode(read_params).encode(), draft_ref=draft_ref
    )
    html_action = _exact_bureaucratic_draft_action(
        packet_ref, query=urlencode(html_params).encode(), draft_ref=draft_ref
    )
    docx_action = _exact_bureaucratic_draft_action(
        packet_ref, query=urlencode(docx_params).encode(), draft_ref=draft_ref
    )
    for action in (read_action, html_action, docx_action):
        appointments.extend((action,))
        appointments.issue("reviewer", action)

    draft_path = f"/api/v1/artifacts/{packet_ref.artifact_id}/drafts/{draft_ref['artifact_id']}"
    export_path = f"{draft_path}/export"
    credentials_for_reopen = credentials("reviewer")

    runtime_config = client.app.state.test_runtime_process_configuration

    def run_reader_process(*, stale: bool) -> dict[str, object]:
        """Recreate an authenticated Runtime from JSON in an independent Python process."""
        # Exact mandates bind the original query bytes. Pass encoded strings,
        # not mappings that a serializer could reorder between processes.
        child_input = json.dumps(
            {
                "runtime": runtime_config,
                "mandate_trust": appointments.trust.model_dump(mode="json"),
                "draft_path": draft_path,
                "export_path": export_path,
                "read_params": urlencode(read_params),
                "html_params": urlencode(html_params),
                "docx_params": urlencode(docx_params),
                "headers": credentials_for_reopen,
                "authored_text": authored_text,
                "stale": stale,
            }
        )
        repo_root = Path(__file__).resolve().parents[4]
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                "--read-saved-draft",
            ],
            input=child_input,
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    str(path) for path in (repo_root / "src", repo_root, repo_root / "tests")
                ),
            },
            capture_output=True,
            check=False,
            text=True,
            # Includes cold imports and application reconstruction on a shared runner.
            timeout=150,
        )
        assert completed.returncode == 0, completed.stderr[-4000:]
        # The app also writes ordinary runtime diagnostics on stdout.
        prefix = "SAVED_DRAFT_RESULT "
        (reply,) = (
            line.removeprefix(prefix)
            for line in completed.stdout.splitlines()
            if line.startswith(prefix)
        )
        return json.loads(reply)

    reopened = run_reader_process(stale=False)
    assert reopened["currentness"] == "current"
    assert reopened["draft_ref"] == draft_ref
    assert reopened["source_ref"] == packet_ref.model_dump(mode="json")
    assert reopened["document"] == saved.json()["document"]
    assert reopened["html_sha256"] is not None
    assert reopened["docx_sha256"] is not None
    assert reopened["html_contains_authored_text"] is True
    assert reopened["docx_contains_authored_text"] is True

    validity_revisions = validity_owner.record_dependency_event(
        event=DecisionDependencyEvent(
            event_id="saved-draft-source-superseded-after-restart",
            dedupe_key="saved-draft-source-superseded-after-restart:1",
            trigger_type=DecisionTriggerType.DATASET_SUPERSEDED,
            status=DecisionValidityStatus.STALE,
            reason="The saved decision's local data snapshot was superseded.",
            dependency_keys=[dependency_key],
        )
    )
    assert len(validity_revisions) == 1, validity_revisions

    # Fresh exact mandates make an authorization replay an invalid explanation
    # for refusal. The changed decision validity remains the deciding gate.
    for action in (read_action, html_action, docx_action):
        appointments.issue("reviewer", action, revision=2)

    stale = run_reader_process(stale=True)
    assert stale["currentness"] == "stale"
    assert stale["currentness_reason"] == "decision_validity_not_current"
    assert stale["historical_document"] == saved.json()["document"]
    assert stale["html_status"] == 409 and stale["docx_status"] == 409
    assert stale["html_code"] == stale["docx_code"] == "bureaucratic_draft_decision_not_current"
    assert stale["refused_exports_have_no_content"] is True


def _read_saved_draft_in_child(config: dict[str, object]) -> dict[str, object]:
    """Recreate Runtime from JSON-only configuration and read the saved decision."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from polisyos.core.security import CellRegistry, CellSpec, SPIFFEIdentityProvider, TenantSpec
    from polisyos.runtime.http.app import create_runtime_api_app
    from polisyos.runtime.http.services.organization_appointments import OrganizationMandateTrust
    from polisyos.runtime.http.services.organization_authority import (
        OrganizationAuthorityLedger,
        OrganizationMembershipSource,
    )
    from polisyos.runtime.quality.substrate_registry import CatalogServingSourceSelection
    from tests.unit.runtime.http.test_temporary_artifact_grants import _LocalPolicy

    runtime = config["runtime"]
    assert isinstance(runtime, dict)
    public_key = Ed25519PublicKey.from_public_bytes(
        bytes.fromhex(str(runtime["identity_public_key"]))
    )
    provider = SPIFFEIdentityProvider(
        keycloak_issuer_url=_ISSUER,
        keycloak_jwks_uri=f"{_ISSUER}/jwks",
        expected_audience=_AUDIENCE,
        allowed_jwt_kids=frozenset({_KEY_ID}),
    )
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=public_key))
    provider._get_jwks_client = lambda _: keys

    registry = CellRegistry()
    cell = CellSpec.model_validate_json(json.dumps(runtime["cell"]))
    registry.register_cell(cell)
    for tenant_id in runtime["tenants"]:
        registry.register_tenant(
            TenantSpec(tenant_id=tenant_id, name=tenant_id, region=cell.region), cell.cell_id
        )

    trust = OrganizationMandateTrust.model_validate_json(json.dumps(config["mandate_trust"]))
    directory = OrganizationAuthorityLedger(
        Path(str(runtime["directory_path"])),
        membership_sources=tuple(
            OrganizationMembershipSource.model_validate_json(json.dumps(source))
            for source in runtime["membership_sources"]
        ),
        mandate_trust=(trust,),
    )
    cas_root = Path(str(runtime["cas_root"]))
    app = create_runtime_api_app(
        cas_root=cas_root,
        core_runs_root=cas_root / "runs",
        enable_security_middlewares=True,
        identity_provider=provider,
        cell_registry=registry,
        opa_client=_LocalPolicy(),
        organization_authority=directory,
        repo_root=Path(str(runtime["repo_root"])),
        catalog_source_selection=CatalogServingSourceSelection.model_validate_json(
            json.dumps(runtime["catalog_source_selection"])
        ),
    )
    headers = config["headers"]
    read_params = config["read_params"]
    html_params = config["html_params"]
    docx_params = config["docx_params"]
    assert isinstance(headers, dict)
    assert (
        isinstance(read_params, str)
        and isinstance(html_params, str)
        and isinstance(docx_params, str)
    )
    draft_path = str(config["draft_path"])
    export_path = str(config["export_path"])
    authored_text = str(config["authored_text"])

    with TestClient(app) as reader:
        reopened = reader.get(draft_path, params=read_params, headers=headers)
        assert reopened.status_code == 200, reopened.text
        body = reopened.json()
        if config["stale"] is True:
            assert body["currentness"] == "stale"
            assert body["currentness_reason"] == "decision_validity_not_current"
            refusals = [
                reader.get(export_path, params=params, headers=headers)
                for params in (html_params, docx_params)
            ]
            assert all(response.status_code == 409 for response in refusals)
            assert all(
                response.json()["code"] == "bureaucratic_draft_decision_not_current"
                for response in refusals
            )
            assert all(
                {"content", "content_base64", "filename"}.isdisjoint(response.json())
                for response in refusals
            )
            return {
                "currentness": body["currentness"],
                "currentness_reason": body["currentness_reason"],
                "historical_document": body["document"],
                "html_status": refusals[0].status_code,
                "docx_status": refusals[1].status_code,
                "html_code": refusals[0].json()["code"],
                "docx_code": refusals[1].json()["code"],
                "refused_exports_have_no_content": True,
            }

        assert body["currentness"] == "current"
        # Same values in a different order are a different authorized request.
        reordered = "&".join(reversed(html_params.split("&")))
        assert reordered != html_params
        denied = reader.get(export_path, params=reordered, headers=headers)
        assert denied.status_code == 403, denied.text
        assert "organization_appointment_not_current" in denied.text
        html = reader.get(export_path, params=html_params, headers=headers)
        assert html.status_code == 200, html.text
        html_body = html.json()
        html_bytes = html_body["content"].encode("utf-8")
        assert html_body["draft_ref"] == body["draft_ref"]
        assert html_body["draft_version"] == 1
        assert html_body["source_ref"] == body["source_ref"]
        assert authored_text in html_body["content"]
        assert html_body["content_sha256"] == "sha256:" + hashlib.sha256(html_bytes).hexdigest()

        docx = reader.get(export_path, params=docx_params, headers=headers)
        assert docx.status_code == 200, docx.text
        docx_body = docx.json()
        docx_bytes = base64.b64decode(docx_body["content_base64"], validate=True)
        assert docx_body["draft_ref"] == body["draft_ref"]
        assert docx_body["draft_version"] == 1
        assert docx_body["source_ref"] == body["source_ref"]
        assert docx_body["content_sha256"] == "sha256:" + hashlib.sha256(docx_bytes).hexdigest()
        with ZipFile(BytesIO(docx_bytes)) as archive:
            word_document = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
        contains_text = authored_text in [
            node.text or "" for node in word_document.findall(".//w:t", _WORD)
        ]
        assert contains_text
        return {
            "currentness": body["currentness"],
            "draft_ref": body["draft_ref"],
            "source_ref": body["source_ref"],
            "document": body["document"],
            "html_sha256": html_body["content_sha256"],
            "docx_sha256": docx_body["content_sha256"],
            "html_contains_authored_text": authored_text in html_body["content"],
            "docx_contains_authored_text": contains_text,
        }


if __name__ == "__main__" and sys.argv[1:2] == ["--read-saved-draft"]:
    child_config = json.load(sys.stdin)
    print(
        "SAVED_DRAFT_RESULT", json.dumps(_read_saved_draft_in_child(child_config), sort_keys=True)
    )
