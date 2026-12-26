"""Render the authorized bureaucratic AST as an editable OOXML draft."""

from __future__ import annotations

import base64
import hashlib
import math
import re
from html import escape
from io import BytesIO
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts.bureaucratic import BureaucraticEditableDocx
from polisyos.runtime.http.services.bureaucratic_rendering import (
    _block_origin_label,
    _document_presentation,
    _document_time_metadata,
)
from polisyos.runtime.http.services.citation_language import read_declared_language

if TYPE_CHECKING:
    from polisyos.core.contracts.bureaucratic import (
        BureaucraticBlock,
        BureaucraticDocument,
        QuantityValue,
    )


_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_WORD_PART_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml"
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_RELS_MIME = "application/vnd.openxmlformats-package.relationships+xml"
_CUSTOM_PROPERTIES = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
_CUSTOM_PROPERTY_TYPES = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
_CUSTOM_PROPERTIES_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.custom-properties+xml"
)


class BureaucraticDocxUnavailableError(ValueError):
    """The selected source cannot be represented without altering document content."""


def _xml(value: str) -> str:
    if _INVALID_XML.search(value):
        raise BureaucraticDocxUnavailableError("The selected draft contains invalid XML text.")
    return escape(value, quote=True)


def _text(value: str, *, language: str | None = None) -> str:
    properties = f'<w:rPr><w:lang w:val="{_xml(language)}"/></w:rPr>' if language else ""
    return f'<w:r>{properties}<w:t xml:space="preserve">{_xml(value)}</w:t></w:r>'


def _paragraph(content: str, *, style: str = "Normal") -> str:
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>{content}</w:p>'


def _cell(content: str, *, header: bool = False) -> str:
    return (
        "<w:tc>"
        + _paragraph(_text(content), style="TableHeader" if header else "Normal")
        + "</w:tc>"
    )


def _number(value: float | None, *, decimal_comma: bool) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    exact = str(value).removesuffix(".0")
    return exact.replace(".", ",") if decimal_comma else exact


def _quantity_table(quantity: QuantityValue, *, language: str) -> str:
    localized = language.lower().split("-", 1)[0] in {"uk", "ru"}
    headings = (
        ("Значення", "Одиниця", "Довірчі інтервали", "Ідентифікатор розрахунку")
        if localized
        else ("Value", "Unit", "Confidence intervals", "Calculation reference")
    )
    point = _number(quantity.point, decimal_comma=localized)
    uncertainty = quantity.uncertainty
    intervals = []
    if uncertainty is not None:
        for label, bounds in (("95%", uncertainty.ci_95), ("80%", uncertainty.ci_80)):
            if bounds is not None:
                low, high = (_number(value, decimal_comma=localized) for value in bounds)
                intervals.append(f"{label} [{low} … {high}]")
    row = (point, quantity.unit.code, " / ".join(intervals) or "—", quantity.lineage.id)
    return (
        '<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/>'
        "<w:tblBorders>"
        + "".join(
            f'<w:{side} w:val="single" w:sz="4" w:color="B8B8B8"/>'
            for side in ("top", "left", "bottom", "right", "insideH", "insideV")
        )
        + "</w:tblBorders></w:tblPr>"
        '<w:tblGrid><w:gridCol w:w="1150"/><w:gridCol w:w="950"/>'
        '<w:gridCol w:w="2790"/><w:gridCol w:w="3936"/></w:tblGrid>'
        "<w:tr><w:trPr><w:tblHeader/></w:trPr>"
        + "".join(_cell(heading, header=True) for heading in headings)
        + "</w:tr><w:tr>"
        + "".join(_cell(value) for value in row)
        + "</w:tr></w:tbl>"
    )


def _link_target(reference: str) -> str | None:
    try:
        url = urlsplit(reference)
        if url.scheme in {"http", "https"} and url.hostname and not (url.username or url.password):
            return reference
    except ValueError:
        pass
    return None


def _source_paragraph(reference: str, links: dict[str, int], *, language: str) -> str:
    label = "Джерело " if language.startswith("uk") else "Source "
    target = _link_target(reference)
    if target is None:
        return _paragraph(_text(label + reference))
    relationship = links.setdefault(target, len(links) + 3)
    hyperlink = (
        f'<w:hyperlink r:id="rId{relationship}"><w:r>'
        '<w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr>'
        f'<w:t xml:space="preserve">{_xml(reference)}</w:t></w:r></w:hyperlink>'
    )
    return _paragraph(_text(label) + hyperlink)


def _selected_citation_source(block: BureaucraticBlock) -> ArtifactRef | None:
    value = block.metadata.get("citation_source")
    if block.authorship.author_role != "citation" or not isinstance(value, dict):
        return None
    try:
        source = ArtifactRef.model_validate(value)
    except ValidationError:
        return None
    artifact_id = str(source.artifact_id)
    if (
        source.manifest_profile_sha256 is None
        or source.media_type != "text/plain"
        or value.get("artifact_id") != artifact_id
        or block.raw_source_refs != [artifact_id]
    ):
        return None
    return source


def _block_paragraphs(
    block: BureaucraticBlock, links: dict[str, int], *, language: str
) -> list[str]:
    paragraphs = []
    if block.title:
        heading = f"{block.number} {block.title}" if block.number else block.title
        paragraphs.append(
            _paragraph(_text(heading), style="Heading1" if block.level == 1 else "Heading2")
        )
    paragraphs.append(_paragraph(_text(_block_origin_label(block, language))))
    if block.text:
        citation_language = read_declared_language(block.metadata.get("content_language"))
        if citation_language is None and block.authorship.author_role == "citation":
            citation_language = read_declared_language(block.metadata.get("citation_language"))
        paragraphs.append(_paragraph(_text(block.text, language=citation_language)))
    paragraphs.extend(_paragraph(_text(item)) for item in block.items)
    if block.quantity is not None:
        paragraphs.append(_quantity_table(block.quantity, language=language))
    sources = dict.fromkeys(
        [*block.raw_source_refs, *(item.id for item in block.provenance if item.id)]
    )
    citation = _selected_citation_source(block)
    for ref in sources:
        if citation is not None and ref == str(citation.artifact_id):
            ref = f"{ref} / {citation.manifest_profile_sha256}"
        paragraphs.append(_source_paragraph(ref, links, language=language))
    for child in block.children:
        paragraphs.extend(_block_paragraphs(child, links, language=language))
    return paragraphs


def _custom_properties(document: BureaucraticDocument, presentation: dict[str, str]) -> str:
    values = (
        ("PolicyOSDocumentStatus", document.status),
        (
            "PolicyOSDraftSchemaVersion",
            str(document.metadata.get("draft_schema_version", "not_saved")),
        ),
        ("PolicyOSDraftVersion", str(document.metadata.get("draft_version", "not_saved"))),
        (
            "PolicyOSSourcePacketSha256",
            str(document.metadata.get("source_packet_sha256", "sha256:" + document.packet_hash)),
        ),
        (
            "PolicyOSRuleVersionStatus",
            str(document.metadata.get("rule_version_status", "not_established")),
        ),
        ("PolicyOSSourceManifestProfileStatus", presentation["profile_status"]),
        ("PolicyOSSourceManifestProfileRaw", presentation["profile_raw"]),
        ("PolicyOSTemplateReviewStatus", document.template.legal_review_status),
        ("PolicyOSTemplateId", document.template.id),
        ("PolicyOSTemplateVersion", document.template.version),
        ("PolicyOSDocumentLanguage", document.language),
        (
            "PolicyOSDocumentTimeRole",
            str(document.metadata.get("timestamp_role", "render_observed_at")),
        ),
        ("PolicyOSTemplateLocale", document.template.locale),
        ("PolicyOSJurisdiction", document.jurisdiction),
        *(
            (
                "PolicyOS" + "".join(part[:1].upper() + part[1:] for part in key.split("-")),
                value,
            )
            for key, value in _document_time_metadata(document).items()
        ),
    )
    properties = "".join(
        f'<property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" '
        f'pid="{index}" name="{_xml(name)}"><vt:lpwstr>{_xml(value)}</vt:lpwstr></property>'
        for index, (name, value) in enumerate(values, start=2)
    )
    return (
        f'<Properties xmlns="{_CUSTOM_PROPERTIES}" xmlns:vt="{_CUSTOM_PROPERTY_TYPES}">'
        f"{properties}</Properties>"
    )


def _styles(language: str) -> str:
    styles = "".join(
        f'<w:style w:type="paragraph" w:styleId="{key}"><w:name w:val="{key}"/>'
        "<w:pPr><w:keepNext/></w:pPr>"
        f'<w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr></w:style>'
        for key, size in (("Title", 34), ("Heading1", 28), ("Heading2", 24), ("TableHeader", 22))
    )
    return (
        f'<w:styles xmlns:w="{_WORD}"><w:docDefaults><w:rPrDefault><w:rPr>'
        '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman"/>'
        f'<w:sz w:val="22"/><w:lang w:val="{_xml(language)}"/>'
        '</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="100"/>'
        "</w:pPr></w:pPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/></w:style>'
        '<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/>'
        '<w:rPr><w:color w:val="164D80"/><w:u w:val="single"/></w:rPr></w:style>'
        f"{styles}</w:styles>"
    )


def render_editable_policy_draft_docx(document: BureaucraticDocument) -> BureaucraticEditableDocx:
    """Project selected draft content into native paragraphs, tables and hyperlinks."""
    links: dict[str, int] = {}
    draft_notice = document.metadata.get("draft_notice")
    notice = draft_notice if isinstance(draft_notice, str) else document.watermark
    presentation = _document_presentation(document)
    fact_pairs = (
        ("document_status_label", "document_status_value"),
        ("profile_label", "profile_display"),
        ("template_review_label", "template_review_value"),
        ("document_language_label", "document_language_value"),
        ("template_language_label", "template_language_value"),
        ("jurisdiction_label", "jurisdiction_value"),
    )
    body = [
        _paragraph(_text(document.title), style="Title"),
        _paragraph(_text(notice)),
        *(
            _paragraph(_text(f"{presentation[label]}: {presentation[value]}"))
            for label, value in fact_pairs
        ),
        _paragraph(_text(f"{document.id} / {document.template.id} / {document.template.version}")),
    ]
    source = document.packet_id
    if presentation["profile_status"] == "reported":
        source = f"{source} / {presentation['profile_raw']}"
    body.append(_paragraph(_text(source)))
    for block in (*document.blocks, *document.annexes):
        body.extend(_block_paragraphs(block, links, language=document.language))
    relationship_links = "".join(
        f'<Relationship Id="rId{index}" Type="{_OFFICE_REL}/hyperlink" '
        f'Target="{_xml(target)}" TargetMode="External"/>'
        for target, index in links.items()
    )
    files = {
        "[Content_Types].xml": (
            f'<Types xmlns="{_CONTENT_TYPES}">'
            f'<Default Extension="rels" ContentType="{_RELS_MIME}"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/docProps/custom.xml" '
            f'ContentType="{_CUSTOM_PROPERTIES_CONTENT_TYPE}"/>'
            '<Override PartName="/word/document.xml" '
            f'ContentType="{_WORD_PART_TYPE}.document.main+xml"/>'
            f'<Override PartName="/word/styles.xml" ContentType="{_WORD_PART_TYPE}.styles+xml"/>'
            f'<Override PartName="/word/header1.xml" ContentType="{_WORD_PART_TYPE}.header+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{_PACKAGE_REL}"><Relationship Id="rId1" '
            f'Type="{_OFFICE_REL}/officeDocument" Target="word/document.xml"/>'
            f'<Relationship Id="rId2" Type="{_OFFICE_REL}/custom-properties" '
            'Target="docProps/custom.xml"/></Relationships>'
        ),
        "docProps/custom.xml": _custom_properties(document, presentation),
        "word/document.xml": (
            f'<w:document xmlns:w="{_WORD}" xmlns:r="{_OFFICE_REL}"><w:body>'
            + "".join(body)
            + '<w:sectPr><w:headerReference w:type="default" r:id="rId2"/>'
            '<w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" '
            'w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
            "</w:sectPr></w:body></w:document>"
        ),
        "word/styles.xml": _styles(document.language),
        "word/header1.xml": (f'<w:hdr xmlns:w="{_WORD}">{_paragraph(_text(notice))}</w:hdr>'),
        "word/_rels/document.xml.rels": (
            f'<Relationships xmlns="{_PACKAGE_REL}">'
            f'<Relationship Id="rId1" Type="{_OFFICE_REL}/styles" Target="styles.xml"/>'
            f'<Relationship Id="rId2" Type="{_OFFICE_REL}/header" Target="header1.xml"/>'
            f"{relationship_links}</Relationships>"
        ),
    }
    buffer = BytesIO()
    with ZipFile(buffer, mode="w", compression=ZIP_DEFLATED) as package:
        for name, source in files.items():
            package.writestr(ZipInfo(name), source, compress_type=ZIP_DEFLATED)
    content = buffer.getvalue()
    return BureaucraticEditableDocx(
        filename=f"{document.genre}-{document.packet_hash[:12]}.docx",
        content_type=_DOCX_TYPE,
        content_base64=base64.b64encode(content).decode("ascii"),
        content_sha256=f"sha256:{hashlib.sha256(content).hexdigest()}",
        byte_size=len(content),
    )
