"""Prove corpus scope and exact text through the ordinary Lex review commands."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import (
    Ed25519Signer,
    PutOptions,
    load_core_json_artifact,
)
from polisyos.data_forge.read_api.legal import (
    LegalSourceRelationReceipt,
    LegalSourceRelationRequest,
    persist_legal_source_attestation,
    persist_legal_source_relation,
    read_legal_source_relation,
)
from polisyos.lex import LegalCorpusRead
from polisyos.lex.normpack.corpus_review import LegalCorpusAction, LegalCorpusRequirement
from tests._helpers.legal_corpus_review import instant, make_legal_corpus_fixture

if TYPE_CHECKING:
    from pydantic import BaseModel

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.lex.normpack.corpus_review import LegalCorpusReviewRequest
    from tests._helpers.legal_corpus_review import LegalCorpusFixture


_INVENTORY = {
    "charter": ("constitutional", (("charter", "c1", "article-4", "en"),)),
    "cross_border": ("international", (("public-cooperation", "x1", "article-9", "en"),)),
    "definition": ("statute", (("notice-act", "n1", "section-2", "en"),)),
    "notice_exception": ("delegated", (("delegated-notice", "e1", "section-2", "en"),)),
    "notice_rule": (
        "statute",
        (
            ("notice-act", "n1", "section-8", "en"),
            ("notice-act", "n2", "section-8", "en"),
            ("notice-act", "repeal", "section-8", "en"),
            ("notice-act", "n3", "section-8", "en"),
        ),
    ),
    "notice_transition": ("interagency", (("transition-order", "t1", "annex-5", "en"),)),
    "procedure": ("internal", (("office-manual", "p1", "item-7", "en"),)),
}
_BEFORE = ("charter", "cross_border", "definition", "notice_exception", "notice_rule")
_AFTER = (*_BEFORE, "notice_transition")
_VERIFIED = {"publish_notice": "verified_source_basis", "retain_records": "verified_source_basis"}
_LIMITED = {"publish_notice": "limited", "retain_records": "verified_source_basis"}


def _write_model(path: Path, model: BaseModel) -> Path:
    path.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return path


def _ordinary(
    case: LegalCorpusFixture,
    directory: Path,
    name: str,
    *,
    command: str,
    flag: str,
    value: BaseModel,
    trust: BaseModel,
) -> subprocess.CompletedProcess[str]:
    selected = _write_model(directory / f"{name}-selected.json", value)
    configured = _write_model(directory / f"{name}-trust.json", trust)
    run = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "lex",
            command,
            "--cas-root",
            str(case.source.path / "cas"),
            flag,
            str(selected),
            "--trust",
            str(configured),
        ],
        capture_output=True,
        text=True,
        timeout=55,
        check=False,
    )
    (directory / f"{name}-stdout.json").write_text(run.stdout, encoding="utf-8")
    (directory / f"{name}-stderr.txt").write_text(run.stderr, encoding="utf-8")
    return run


def _review(
    case: LegalCorpusFixture,
    directory: Path,
    name: str,
    selected: LegalCorpusReviewRequest | ArtifactRef,
) -> LegalCorpusRead:
    run = _ordinary(
        case,
        directory,
        name,
        command="review-corpus",
        value=selected,
        trust=case.trust,
        flag="--read" if hasattr(selected, "artifact_id") else "--request",
    )
    assert run.returncode == 0, run.stderr
    return LegalCorpusRead.model_validate_json(run.stdout)


def _replace(
    case: LegalCorpusFixture, selected: str, alternate: ArtifactRef
) -> LegalCorpusReviewRequest:
    expected = case.versions[selected].relation_ref
    return case.request.model_copy(
        update={
            "relation_refs": tuple(
                alternate if ref == expected else ref for ref in case.request.relation_refs
            )
        }
    )


def _inventory(read: LegalCorpusRead) -> dict:
    return {
        req.requirement_id: (
            req.level,
            tuple(
                (v.target.act_id, v.target.version_id, v.target.provision_id, v.target.language)
                for v in req.versions
            ),
        )
        for req in read.inventory
    }


def test_fresh_corpus_reader_reconciles_every_selected_position_and_temporal_boundary(
    tmp_path: Path,
) -> None:
    """Read six levels, a deep exception, an amendment, and independent local coverage."""
    (tmp_path / "independent-oracle.json").write_text(
        json.dumps(
            {
                "inventory": _INVENTORY,
                "legal_segments": [
                    {"start": "2026-07-01", "end": "2026-08-01", "version": "n1", "roots": _BEFORE},
                    {"start": "2026-08-01", "end": "2026-10-01", "version": "n2", "roots": _AFTER},
                ],
                "before_cutoff": "2026-09-30T00:00:00Z",
                "late_knowledge_cutoff": "2026-10-06T00:00:00Z",
                "late_repeal_effective": "2026-09-01",
                "reference_edges": {
                    "notice_rule": ["charter", "cross_border", "notice_exception"],
                    "notice_exception": ["definition"],
                },
                "unaffected_action": {"retain_records": ["procedure"]},
                "expected_future": "n3",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    case = make_legal_corpus_fixture(tmp_path / "archive")
    produced = _review(case, tmp_path, "corpus-producer", case.request)
    baseline = _review(case, tmp_path, "corpus-fresh-reader", produced.review_ref)
    assert produced == baseline and baseline.review_ref == case.review_ref
    assert _inventory(baseline) == _INVENTORY
    assert len(baseline.request.relation_refs) == sum(
        len(versions) for _, versions in _INVENTORY.values()
    )
    assert baseline.refused_relations == {} and baseline.unexpected_relations == ()
    assert baseline.authoritative_for == "selected_legal_source_coverage"
    assert "legal_effect" in baseline.may_not_use_for
    assert baseline.scope.territory == "north" and baseline.scope.population == "residents"
    assert baseline.scope.purpose == "legal-corpus-review" and baseline.scope.jurisdiction == "TEST"
    assert [v.target.version_id for v in baseline.future_versions] == ["n3"]
    assert [(s.start, s.end) for s in baseline.segments] == [
        (date(2026, 7, 1), date(2026, 8, 1)),
        (date(2026, 8, 1), date(2026, 10, 1)),
    ]
    for segment, edition, roots in zip(
        baseline.segments, ("n1", "n2"), (_BEFORE, _AFTER), strict=True
    ):
        rows = {r.requirement_id: r for r in segment.rows}
        assert segment.required_by_action == {
            "publish_notice": roots,
            "retain_records": ("procedure",),
        }
        assert segment.action_coverage == _VERIFIED
        assert rows["notice_rule"].relation is not None
        assert rows["notice_rule"].relation.target.version_id == edition
        assert rows["notice_rule"].relation.published_at < instant(segment.start)
        assert rows["notice_rule"].relation.known_at <= baseline.request.knowledge_cutoff
        assert rows["notice_rule"].relation.effective_from == segment.start
        assert {d.requirement_id for d in rows["notice_rule"].dependencies} >= {
            "charter",
            "cross_border",
            "notice_exception",
        }
        assert [(d.kind, d.requirement_id) for d in rows["notice_exception"].dependencies] == [
            ("definition", "definition")
        ]
        assert all(r.status == "verified" and r.relation is not None for r in rows.values())

    late = _review(
        case,
        tmp_path,
        "late-repeal",
        case.request.model_copy(update={"knowledge_cutoff": instant(date(2026, 10, 6))}),
    )
    assert [s.start for s in late.segments] == [
        date(2026, 7, 1),
        date(2026, 8, 1),
        date(2026, 9, 1),
    ]
    assert [s.action_coverage for s in late.segments] == [_VERIFIED, _VERIFIED, _LIMITED]
    withdrawn = next(r for r in late.segments[-1].rows if r.requirement_id == "notice_rule")
    assert (
        withdrawn.status == "repealed" and withdrawn.reason == "verified_withdrawal_at_legal_date"
    )
    assert withdrawn.relation is not None and withdrawn.relation.known_at == instant(
        date(2026, 10, 5)
    )
    assert _review(case, tmp_path, "historical-reopen", baseline.review_ref) == baseline


def test_same_count_replacements_withhold_only_dependent_scope(tmp_path: Path) -> None:
    """Replace the decisive same-edition text or omit it without changing the count."""
    case = make_legal_corpus_fixture(tmp_path / "archive")
    expected = case.versions["exception"]
    controls = (
        (
            "wrong-language",
            expected.target.model_copy(update={"language": "es"}),
            case.source.scope,
            "language_mismatch",
        ),
        (
            "neighboring-territory",
            expected.target,
            case.source.scope.model_copy(update={"territory": "south"}),
            "scope_mismatch",
        ),
        (
            "different-edition",
            expected.target.model_copy(update={"version_id": "candidate"}),
            case.source.scope,
            "unavailable",
        ),
    )
    for name, target, scope, reason in controls:
        alternate = case.source.version(
            name,
            target=target,
            level="delegated",
            quote=f"Controlled alternate text {name}.",
            scope=scope,
            starts=expected.effective_from,
            known=expected.known_at.date(),
        )
        request = _replace(case, "exception", alternate.relation_ref)
        assert len(request.relation_refs) == len(case.request.relation_refs) == 10
        limited = _review(case, tmp_path, name, request)
        assert limited.inventory == case.profile.requirements
        assert limited.unexpected_relations == (alternate.relation_ref,)
        for segment in limited.segments:
            rows = {row.requirement_id: row for row in segment.rows}
            assert segment.action_coverage == _LIMITED
            assert rows["notice_exception"].status == reason
            assert rows["notice_exception"].relation is None
            assert rows["notice_rule"].status == "unresolved_dependency"
            assert rows["notice_rule"].reason == "required_relations_unresolved:notice_exception"
            assert rows["procedure"].status == "verified"

    hidden = LegalCorpusRequirement(requirement_id="sealed_order", level="interagency")
    hidden_action = LegalCorpusAction(
        action_id="apply_sealed_order", requirements=("sealed_order",)
    )
    profile = case.profile.model_copy(
        update={
            "requirements": (*case.profile.requirements, hidden),
            "actions": (*case.profile.actions, hidden_action),
        }
    )
    hidden_read = _review(
        case,
        tmp_path,
        "unavailable-declared-position",
        case.request.model_copy(update={"profile_ref": case.source.sign_profile(profile)}),
    )
    for segment in hidden_read.segments:
        rows = {row.requirement_id: row for row in segment.rows}
        assert segment.action_coverage == {**_VERIFIED, "apply_sealed_order": "limited"}
        assert rows["sealed_order"].status == "unavailable"
        assert rows["sealed_order"].relation is None

    # Retain native kind, schema, owner and exact selected input edges while changing the output.
    raw = load_core_json_artifact(case.store, limited.review_ref)
    raw["segments"][0]["action_coverage"]["publish_notice"] = "verified_source_basis"
    preserved = case.store.get_manifest(limited.review_ref)
    changed_ref = case.store.put_json(
        raw,
        PutOptions(
            kind=preserved.kind,
            media_type=preserved.media_type,
            schema=preserved.artifact_schema,
            producer=preserved.producer,
            inputs=preserved.inputs,
        ),
        return_selected_profile=True,
    )
    changed = _ordinary(
        case,
        tmp_path,
        "false-green-readback",
        command="review-corpus",
        flag="--read",
        value=changed_ref,
        trust=case.trust,
    )
    assert changed.returncode != 0 and "legal_corpus_replay_mismatch" in changed.stderr


@pytest.mark.integration
@pytest.mark.parametrize("document_role", ["amendment_proposal", "imported_state"])
def test_non_normative_document_roles_cannot_enter_the_legal_source_relation(
    tmp_path: Path, document_role: str
) -> None:
    case = make_legal_corpus_fixture(tmp_path / document_role)
    source = case.source
    original = source.attestations["exception"]

    with pytest.raises(ValueError, match="legal_source_document_role_not_normative"):
        source.version(
            f"role-{document_role}",
            target=original.target,
            level="statute",
            quote="The proposed annual income limit is 25 000 units.",
            starts=date(2026, 1, 1),
            known=date(2026, 1, 1),
            document_role=document_role,  # type: ignore[arg-type]
        )

    assert f"role-{document_role}" not in case.versions
    assert source.attestations[f"role-{document_role}"].target == original.target


@pytest.mark.integration
def test_original_version_role_requires_the_existing_independent_source_review(
    tmp_path: Path,
) -> None:
    case = make_legal_corpus_fixture(tmp_path / "original-version")
    source = case.source
    original = source.attestations["exception"]
    version = source.version(
        "original-edition",
        target=original.target.model_copy(update={"version_id": "v0"}),
        level="statute",
        quote="The original published limit is 20 000 units.",
        starts=date(2025, 1, 1),
        known=date(2025, 1, 1),
        document_role="original_version",
    )

    receipt = read_legal_source_relation(
        source.store, version.relation_ref, trust=source.trust.source_trust
    )
    assert receipt.document_role == "original_version"
    assert receipt.authoritative_for == "selected_source_text"
    assert "current_law" in receipt.may_not_use_for


@pytest.mark.integration
def test_native_source_relation_rejects_unverified_quotes_and_authority(tmp_path: Path) -> None:
    """Hold source claims with retained citation labels when decisive provenance changes."""
    case = make_legal_corpus_fixture(tmp_path / "archive")
    source = case.source
    original = source.attestations["exception"]
    trust = case.trust.source_trust
    positive = _ordinary(
        case,
        tmp_path,
        "source-fresh-reader",
        command="verify-source-relation",
        flag="--read",
        value=case.versions["exception"].relation_ref,
        trust=trust,
    )
    assert positive.returncode == 0, positive.stderr
    exact = LegalSourceRelationReceipt.model_validate_json(positive.stdout)
    assert exact.target == original.target and exact.span.quote == original.span.quote
    assert exact.authoritative_for == "selected_source_text"
    assert exact.document_role == "source_document"
    assert exact.document_role_authority == "source_annotation_only"
    assert {"legal_effect", "current_law"}.issubset(exact.may_not_use_for)

    alternatives = (
        (
            "spoof-url",
            {"canonical_url": "http://127.0.0.1/corpus/alternate"},
            "legal_source_untrusted_publisher_or_url",
        ),
        (
            "wrong-citation-target",
            {"target": original.target.model_copy(update={"provision_id": "section-unknown"})},
            "legal_source_untrusted_citation_target",
        ),
        (
            "wrong-version",
            {"doc_version_id": "altered-version"},
            "legal_source_exact_version_or_transport_mismatch",
        ),
        (
            "wrong-hash",
            {"raw_sha256": "sha256:" + "0" * 64},
            "legal_source_exact_version_or_transport_mismatch",
        ),
        (
            "wrong-jurisdiction",
            {"scope": original.scope.model_copy(update={"jurisdiction": "OTHER"})},
            "legal_source_exact_version_or_transport_mismatch",
        ),
        (
            "wrong-time",
            {"published_at": None, "known_at": instant(date(2025, 1, 1))},
            "legal_source_exact_version_or_transport_mismatch",
        ),
        (
            "unofficial-language",
            {"language_role": "unofficial_translation"},
            "legal_source_unofficial_language_rendition",
        ),
        (
            "signed-paraphrase",
            {"span": original.span.model_copy(update={"quote": "Policy interpretation."})},
            "document_quote_mismatch",
        ),
    )
    for name, updates, reason in alternatives:
        altered = original.model_copy(update=updates)
        attestation_ref = persist_legal_source_attestation(case.store, altered)
        case.store.sign_artifact(
            attestation_ref,
            Ed25519Signer(source.source_key.private_key),
            signer_identity=original.reviewer_id,
        )
        request = LegalSourceRelationRequest(attestation_ref=attestation_ref)
        _write_model(tmp_path / f"{name}-request.json", request)
        with pytest.raises(ValueError, match=reason):
            persist_legal_source_relation(case.store, request, trust=trust)

    wrong_recipient = trust.model_copy(
        update={"recipient": trust.recipient.model_copy(update={"subject": "outside-recipient"})}
    )
    mismatch = _ordinary(
        case,
        tmp_path,
        "unknown-recipient",
        command="verify-source-relation",
        flag="--read",
        value=case.versions["exception"].relation_ref,
        trust=wrong_recipient,
    )
    assert mismatch.returncode != 0 and "source_grant_recipient_mismatch" in mismatch.stderr

    self_signed = original.model_copy(update={"level": "statute"})
    reference = persist_legal_source_attestation(case.store, self_signed)
    case.store.sign_artifact(
        reference,
        Ed25519Signer(source.holder_key.private_key),
        signer_identity=original.reviewer_id,
    )
    with pytest.raises(ValueError, match="legal_source_independent_attestation_signature_required"):
        persist_legal_source_relation(
            case.store, LegalSourceRelationRequest(attestation_ref=reference), trust=trust
        )

    no_relation = _ordinary(
        case,
        tmp_path,
        "signature-without-relation",
        command="verify-source-relation",
        flag="--read",
        value=exact.attestation_ref,
        trust=trust,
    )
    assert (
        no_relation.returncode != 0
        and "legal_source_selected_profile_mismatch" in no_relation.stderr
    )
