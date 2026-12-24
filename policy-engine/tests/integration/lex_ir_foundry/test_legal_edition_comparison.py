"""Exercise Fabric source custody and the exact native Lex comparison."""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import TYPE_CHECKING

import pytest
from _helpers.legal_corpus_review import LegalCorpusSourceFixture, instant

from polisyos.core.artifacts import (
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.data_forge.read_api.legal import LegalCitationTarget, LegalSourceScope
from polisyos.fabric.ingestion.source_rights import SourceHolder, SourceRecipient
from polisyos.ir import NormPack, NormRef, NormRule, RuleType
from polisyos.ir.loading import CitationRef, DocumentRef
from polisyos.lex.knowledge.multilingual_assurance import (
    read_source_rendition_assurance,
    revoke_assurance,
    run_source_rendition_assurance,
)
from polisyos.lex.legal_evaluation.edition_comparison import (
    LegalEditionBranch,
    LegalEditionCase,
    LegalEditionComparisonRequest,
    compare_legal_editions,
    evaluate_legal_edition_case,
    read_legal_edition_comparison,
)
from polisyos.lex.legal_evaluation.impact_diff import load_norm_impact_report
from polisyos.lex.normpack.applicability_report import build_normative_applicability_report
from polisyos.lex.normpack.corpus_review import (
    LegalCorpusAction,
    LegalCorpusDependency,
    LegalCorpusProfile,
    LegalCorpusRequirement,
    LegalCorpusReviewRequest,
    execute_legal_corpus_review,
)

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic import BaseModel

    from polisyos.core.artifacts import ArtifactRef
    from polisyos.data_forge.read_api.legal import LegalSourceLevel
    from polisyos.lex.legal_evaluation.edition_comparison import LegalEditionComparisonRead
    from polisyos.lex.normpack.corpus_review import LegalCorpusVersion

_START = date(2026, 7, 1)
_CHANGE = date(2026, 8, 1)
_END = date(2026, 10, 1)
_TITLE = "District limited transfer rule"
_EXCEPTION = LegalCorpusDependency(requirement_id="exception", kind="exception")


def _source(tmp_path: Path) -> LegalCorpusSourceFixture:
    return LegalCorpusSourceFixture(
        store=FileSystemCAS(tmp_path / "cas"),
        path=tmp_path,
        scope=LegalSourceScope(
            domain="limited_transfer",
            jurisdiction="TEST",
            territory="north",
            population="district-desks",
            purpose="legal-corpus-review",
            audience="local-review",
        ),
        holder=SourceHolder(issuer_id="district-archive", tenant_id="district", cell_id="archive"),
        recipient=SourceRecipient(tenant_id="local-research", cell_id="review", subject="analyst"),
    )


def _versions(source: LegalCorpusSourceFixture) -> dict[str, LegalCorpusVersion]:
    def issue(
        label: str,
        quote: str,
        *,
        act: str,
        level: LegalSourceLevel,
        version: str = "v1",
        language: str = "en",
        starts: date = _START,
        dependencies: tuple[LegalCorpusDependency, ...] = (),
    ) -> LegalCorpusVersion:
        return source.version(
            label,
            target=LegalCitationTarget(
                act_id=act, version_id=version, provision_id="section-1", language=language
            ),
            level=level,
            quote=quote,
            starts=starts,
            known=starts - timedelta(days=7),
            dependencies=dependencies,
            language_role="original" if language == "en" else "official_equivalent",
        )

    versions = {
        "exception": issue(
            "exception",
            "An accredited specialist desk is exempt from the transfer limit.",
            act="exception-order",
            level="delegated",
        ),
        "strict": issue(
            "strict",
            "The transfer gate includes requests at the exact field boundary.",
            act="gate-interpretation",
            level="internal",
        ),
        "inclusive": issue(
            "inclusive",
            "A request at the exact field boundary can pass the transfer gate.",
            act="permitted-interpretation",
            level="internal",
        ),
        "retention": issue(
            "retention",
            "Keep one audit copy in the approved register.",
            act="retention-order",
            level="internal",
        ),
        "unrelated": issue(
            "unrelated",
            "The district archive closes at noon.",
            act="office-hours",
            level="delegated",
        ),
    }
    for stage, identity, effective, english, french in (
        (
            "baseline",
            "v1",
            _START,
            "Transfer no more than three fields.",
            "Ne transférer que trois champs au maximum.",
        ),
        (
            "proposed",
            "v2",
            _CHANGE,
            "There is a transfer gate at the three-field boundary.",
            "Un contrôle intervient à la limite de trois champs.",
        ),
        (
            "hidden",
            "v3",
            _CHANGE,
            "There is a transfer gate at the four-field boundary.",
            "Un contrôle intervient à la limite de quatre champs.",
        ),
    ):
        for language, clause in (("en", english), ("fr", french)):
            label = f"{stage}-{language}"
            versions[label] = issue(
                label,
                f"{_TITLE}. {clause}",
                act="district-transfer-act",
                version=identity,
                level="statute",
                language=language,
                starts=effective,
                dependencies=(_EXCEPTION,),
            )
    return versions


def _review_request(
    source: LegalCorpusSourceFixture, versions: dict[str, LegalCorpusVersion], edition: str
) -> LegalCorpusReviewRequest:
    requirements = (
        *(
            LegalCorpusRequirement(
                requirement_id=f"transfer-{language}",
                level="statute",
                versions=(versions[f"baseline-{language}"], versions[f"{edition}-{language}"]),
            )
            for language in ("en", "fr")
        ),
        LegalCorpusRequirement(
            requirement_id="exception", level="delegated", versions=(versions["exception"],)
        ),
        *(
            LegalCorpusRequirement(requirement_id=key, level="internal", versions=(versions[key],))
            for key in ("strict", "inclusive", "retention")
        ),
    )
    profile = LegalCorpusProfile(
        profile_id=source.trust.source_trust.profile_id,
        reviewer_id=source.trust.reviewer_id,
        scope=source.scope,
        actions=(
            LegalCorpusAction(
                action_id="transfer",
                requirements=("transfer-en", "transfer-fr", "strict", "inclusive"),
            ),
            LegalCorpusAction(action_id="retain_records", requirements=("retention",)),
        ),
        requirements=requirements,
    )
    return LegalCorpusReviewRequest(
        profile_ref=source.sign_profile(profile),
        relation_refs=tuple(
            version.relation_ref for requirement in requirements for version in requirement.versions
        ),
        start=_START,
        end=_END,
        knowledge_cutoff=instant(_END - timedelta(days=1)),
    )


def _pack(
    source: LegalCorpusSourceFixture,
    versions: dict[str, LegalCorpusVersion],
    interpretation: str,
    stage: str,
    condition: str,
    *,
    effective: date | None = None,
) -> ArtifactRef:
    def citation(label: str) -> NormRef:
        target = versions[label].target
        selected = source.attestations[label]
        digest = "sha256:" + hashlib.sha256(selected.span.quote.encode()).hexdigest()
        return NormRef(
            provision_id=target.provision_id,
            citations=[
                CitationRef(
                    doc=DocumentRef(
                        doc_id=target.act_id,
                        doc_version_id=target.version_id,
                        doc_version_ref=str(selected.source_ref.artifact_id),
                    ),
                    locator=selected.span.locator,
                    text_hash=digest,
                    evidence_ref=str(versions[label].relation_ref.artifact_id),
                )
            ],
        )

    inputs = (f"{stage}-en", f"{stage}-fr", "exception", interpretation, "retention")
    pack = NormPack(
        pack_id=f"district-transfer-{interpretation}-{stage}",
        jurisdiction=source.scope.jurisdiction,
        effective_date=(effective or (_START if stage == "baseline" else _CHANGE)).isoformat(),
        metadata={"title": _TITLE},
        norms=[
            NormRule(
                norm_id="transfer-limit",
                provision_refs=[citation(label) for label in inputs[:-1]],
                description="The field count is inside the transfer threshold.",
                rule_type=RuleType.OBLIGATION,
                backend_refs=["expr_ast"],
                backend_metadata={
                    "when": "action_id == 'transfer' and group_id != 'specialist'",
                    "must": condition,
                },
            ),
            NormRule(
                norm_id="retention",
                provision_refs=[citation("retention")],
                description="The audit copy is ready for deposit.",
                rule_type=RuleType.OBLIGATION,
                backend_refs=["expr_ast"],
                backend_metadata={
                    "when": "action_id == 'retain_records'",
                    "must": "retention_ready",
                },
            ),
        ],
    )
    return source.store.put_json(
        pack.model_dump(mode="json"),
        PutOptions(
            kind="lex.norm_pack",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.NormPack", version="1.0"),
            inputs=[
                input_ref_from_artifact_ref(
                    versions[label].relation_ref, role="norm_source_relation"
                )
                for label in inputs
            ],
        ),
        return_selected_profile=True,
    )


def _cases() -> tuple[LegalEditionCase, ...]:
    return tuple(
        LegalEditionCase(
            case_id=key,
            date=policy_day,
            action_id=action,
            group_id=group,
            facts={"fields": fields, "retention_ready": True},
        )
        for key, policy_day, action, group, fields in (
            ("before", _CHANGE - timedelta(days=1), "transfer", "ordinary", 3),
            ("boundary", _CHANGE, "transfer", "ordinary", 3),
            ("below", _CHANGE, "transfer", "ordinary", 2),
            ("above", _CHANGE, "transfer", "ordinary", 4),
            ("exempt", _CHANGE, "transfer", "specialist", 5),
            ("retention", _CHANGE, "retain_records", "ordinary", 4),
        )
    )


def _write(path: Path, model: BaseModel) -> None:
    path.write_text(model.model_dump_json(indent=2) + "\n")


def _oracle(readback: LegalEditionComparisonRead) -> dict[str, dict[str, tuple[str, str]]]:
    return {
        branch.branch_id: {
            row.case_id: (row.baseline.status, row.proposed.status)
            for row in readback.rows
            if row.branch_id == branch.branch_id
        }
        for branch in readback.request.branches
    }


def test_exact_editions_competing_sources_and_scoped_exception_removal(tmp_path: Path) -> None:
    source = _source(tmp_path)
    store = source.store
    versions = _versions(source)
    review_request = _review_request(source, versions, "proposed")
    corpus = execute_legal_corpus_review(store, review_request, trust=source.trust)
    branches = tuple(
        LegalEditionBranch(
            branch_id=reading,
            baseline_pack_ref=_pack(source, versions, reading, "baseline", "fields <= 3"),
            proposed_pack_ref=_pack(source, versions, reading, "proposed", expression),
        )
        for reading, expression in (("strict", "fields < 3"), ("inclusive", "fields <= 3"))
    )
    request = LegalEditionComparisonRequest(corpus_ref=corpus, branches=branches, cases=_cases())
    exact_ref = compare_legal_editions(store, request, trust=source.trust)
    readback = read_legal_edition_comparison(
        FileSystemCAS(tmp_path / "cas"), exact_ref, trust=source.trust
    )
    normative_report = build_normative_applicability_report(
        target_context={"jurisdiction": "UA", "as_of": _START.isoformat()},
        candidate_norms=[],
        legal_edition_comparison=readback,
    )
    edition_projection = normative_report["legal_edition_assessment"]
    assert edition_projection["status"] == "candidate_comparison"
    assert edition_projection["authority_purpose"] == "finite_candidate_interpretation"
    assert "publication_authority" in edition_projection["may_not_use_for"]
    assert edition_projection["denominator"]["compared_count"] == readback.compared_count
    projected_rows = {(row["branch_id"], row["case_id"]): row for row in edition_projection["rows"]}
    for row in readback.rows:
        projected = projected_rows[(row.branch_id, row.case_id)]
        assert projected["candidate_disposition"] == row.candidate_disposition
        assert projected["source_coverage"] == row.source_coverage
        assert projected["history_coverage"] == row.history_coverage
        assert projected["effect_assessment"] == row.effect_assessment
        assert projected["effect_limitations"] == list(row.effect_limitations)

    allowed, blocked = "candidate_compliant", "candidate_blocked"
    expected = {
        "inclusive": {
            "before": (allowed, allowed),
            "boundary": (allowed, allowed),
            "below": (allowed, allowed),
            "above": (blocked, blocked),
            "exempt": (allowed, allowed),
            "retention": (allowed, allowed),
        }
    }
    expected["strict"] = expected["inclusive"] | {"boundary": (allowed, blocked)}
    assert _oracle(readback) == expected
    assert (readback.compared_count, readback.changed_count, readback.changed_case_ids) == (
        12,
        1,
        ("boundary",),
    )
    assert readback.schema_version == "1.1"
    assert readback.rule_version == "lex.edition_comparison.expr_ast.v2"
    assert readback.conditional_effect_count == 0
    assert readback.conditional_effect_case_ids == ()
    assert all(row.source_coverage == "complete_candidate" for row in readback.rows)
    assert all(row.candidate_disposition == row.proposed.status for row in readback.rows)
    assert all(row.history_coverage == "complete_candidate" for row in readback.rows)
    for row in readback.rows:
        if row.case_id == "before":
            assert row.effect_assessment == "not_yet_effective"
            assert row.changed_action_sets == row.observed_changed_action_sets == ()
        else:
            assert row.effect_assessment == "candidate"
            assert row.changed_action_sets == row.observed_changed_action_sets
    assert all(
        row.effective_edition == ("baseline" if row.case_id == "before" else "proposed")
        for row in readback.rows
    )
    assert readback.assurance.coverage == "complete_candidate"
    assert {source.language for source in readback.assurance.renditions} == {"en", "fr"}
    assert len(readback.assurance.renditions) == 12
    assert all(
        row.quote_sha256 and row.relation_ref and row.source_ref
        for row in readback.assurance.renditions
    )
    assert readback.assurance.equivalence_established is False
    assert readback.assurance.signer is None
    assert readback.assurance.qualified_holders == readback.assurance.trust_roots == ()
    assert readback.assurance.withheld_propositions == ("WP-11", "WP-12")
    history_only_refs = {
        artifact_ref_identity_key(versions["baseline-en"].relation_ref),
        artifact_ref_identity_key(versions["baseline-fr"].relation_ref),
    }
    history_only_request = review_request.model_copy(
        update={
            "relation_refs": tuple(
                ref
                for ref in review_request.relation_refs
                if artifact_ref_identity_key(ref) not in history_only_refs
            )
        }
    )
    history_only_corpus = execute_legal_corpus_review(
        store, history_only_request, trust=source.trust
    )
    history_only_ref = compare_legal_editions(
        store, request.model_copy(update={"corpus_ref": history_only_corpus}), trust=source.trust
    )
    history_only = read_legal_edition_comparison(
        FileSystemCAS(tmp_path / "cas"), history_only_ref, trust=source.trust
    )
    assert _oracle(history_only) == expected
    conditional_effects = [
        row for row in history_only.rows if row.effect_assessment == "conditional"
    ]
    assert history_only.conditional_effect_count == len(conditional_effects)
    assert history_only.conditional_effect_case_ids == tuple(
        sorted({row.case_id for row in conditional_effects})
    )
    for row in history_only.rows:
        if row.case_id == "before":
            continue
        if row.action_id == "transfer":
            assert row.effective_edition == "proposed"
            assert row.candidate_disposition == row.proposed.status
            assert row.source_coverage == "complete_candidate"
            assert row.history_coverage == "limited"
            assert row.history_limitations
            assert set(row.history_limitations) <= set(row.effect_limitations)
            assert row.effect_assessment == "conditional"
            assert row.changed_action_sets == ()
        else:
            assert row.candidate_disposition == "candidate_compliant"
            assert row.history_coverage == "complete_candidate"
            assert row.effect_assessment == "candidate"
    strict_boundary = next(
        row for row in history_only.rows if row.case_id == "boundary" and row.branch_id == "strict"
    )
    assert strict_boundary.observed_changed_action_sets == ("allowed", "forbidden")

    boundary = {row.branch_id: row for row in readback.rows if row.case_id == "boundary"}
    for branch in branches:
        reading = boundary[branch.branch_id]
        assert {b.requirement_id for b in reading.proposed_bindings} >= {
            branch.branch_id,
            "exception",
        }
        other = "strict" if branch.branch_id == "inclusive" else "inclusive"
        assert not any(b.requirement_id == other for b in reading.proposed_bindings)
        report = load_norm_impact_report(store, reading.impact_report_ref)
        assert report.diff_binding == "exact_selected"
        assert report.diff is not None
        assert report.diff.modified_count == 1
        assert set(report.report.passes_executed) == {"legal"}
    assert boundary["strict"].changed_action_sets == ("allowed", "forbidden")
    assert boundary["inclusive"].changed_action_sets == ()

    legacy_manifest = store.get_manifest(exact_ref)
    legacy_payload = load_core_json_artifact(store, exact_ref)
    legacy_payload["schema_version"] = "1.0"
    legacy_payload.pop("conditional_effect_count")
    legacy_payload.pop("conditional_effect_case_ids")
    for row in legacy_payload["rows"]:
        for name in (
            "history_coverage",
            "history_limitations",
            "semantic_limitations",
            "effect_assessment",
            "observed_changed_action_sets",
            "effect_limitations",
        ):
            row.pop(name)
    legacy_ref = store.put_json(
        legacy_payload,
        PutOptions(
            kind=legacy_manifest.kind,
            media_type=legacy_manifest.media_type,
            schema=SchemaInfo(name="polisyos.lex.LegalEditionComparison", version="1.0"),
            producer=legacy_manifest.producer.model_copy(update={"version": "1.0"}),
            inputs=list(legacy_manifest.inputs),
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="legal_edition_comparison_legacy_reissue_required"):
        read_legal_edition_comparison(
            FileSystemCAS(tmp_path / "cas"), legacy_ref, trust=source.trust
        )

    semantic_request = request.model_copy(
        update={
            "branches": tuple(
                branch.model_copy(
                    update={
                        "proposed_pack_ref": _pack(
                            source, versions, branch.branch_id, "proposed", "fields"
                        )
                    }
                )
                if branch.branch_id == "strict"
                else branch
                for branch in request.branches
            )
        }
    )
    semantic_ref = compare_legal_editions(store, semantic_request, trust=source.trust)
    semantic = read_legal_edition_comparison(
        FileSystemCAS(tmp_path / "cas"), semantic_ref, trust=source.trust
    )
    semantic_boundary = next(
        row for row in semantic.rows if row.branch_id == "strict" and row.case_id == "boundary"
    )
    assert semantic_boundary.proposed.status == "conditional"
    assert semantic_boundary.candidate_disposition == "conditional"
    assert semantic_boundary.source_coverage == "complete_candidate"
    assert semantic_boundary.history_coverage == "complete_candidate"
    assert semantic_boundary.semantic_limitations == (
        "selected_evaluation:transfer-limit:expression_unresolved",
    )
    assert semantic_boundary.effect_assessment == "conditional"
    assert semantic_boundary.effect_limitations == semantic_boundary.semantic_limitations
    assert semantic_boundary.observed_changed_action_sets == ("allowed",)
    assert semantic_boundary.changed_action_sets == ()

    incomplete_input = review_request.model_copy(
        update={
            "relation_refs": tuple(
                ref
                if ref != versions["exception"].relation_ref
                else versions["unrelated"].relation_ref
                for ref in review_request.relation_refs
            )
        }
    )
    assert len(incomplete_input.relation_refs) == len(review_request.relation_refs)
    incomplete_corpus = execute_legal_corpus_review(store, incomplete_input, trust=source.trust)
    limited_request = request.model_copy(update={"corpus_ref": incomplete_corpus})
    limited_ref = compare_legal_editions(store, limited_request, trust=source.trust)
    limited = read_legal_edition_comparison(
        FileSystemCAS(tmp_path / "cas"), limited_ref, trust=source.trust
    )
    assert _oracle(limited) == expected
    assert limited.assurance.coverage == "limited"
    for row in limited.rows:
        if row.action_id == "transfer":
            assert row.candidate_disposition == "conditional"
            assert row.source_coverage == "limited"
            assert "exception" in row.open_source_requirements
        else:
            assert row.candidate_disposition == allowed
            assert row.source_coverage == "complete_candidate"
            assert row.open_source_requirements == ()

    hidden_corpus = execute_legal_corpus_review(
        store, _review_request(source, versions, "hidden"), trust=source.trust
    )
    hidden_request = request.model_copy(
        update={
            "corpus_ref": hidden_corpus,
            "branches": tuple(
                branch.model_copy(
                    update={
                        "proposed_pack_ref": _pack(
                            source, versions, branch.branch_id, "hidden", expression
                        )
                    }
                )
                for branch, expression in zip(branches, ("fields < 4", "fields <= 4"), strict=True)
            ),
        }
    )
    hidden_ref = compare_legal_editions(store, hidden_request, trust=source.trust)
    hidden = read_legal_edition_comparison(
        FileSystemCAS(tmp_path / "cas"), hidden_ref, trust=source.trust
    )
    hidden_expected = {
        "strict": expected["strict"] | {"boundary": (allowed, allowed)},
        "inclusive": expected["inclusive"] | {"above": (blocked, allowed)},
    }
    assert _oracle(hidden) == hidden_expected
    assert (hidden.compared_count, hidden.changed_count, hidden.changed_case_ids) == (
        12,
        1,
        ("above",),
    )
    assert all(row.source_coverage == "complete_candidate" for row in hidden.rows)
    for ordinary, alternate in zip(readback.request.branches, hidden.request.branches, strict=True):
        old_payload = load_core_json_artifact(store, ordinary.proposed_pack_ref)
        new_payload = load_core_json_artifact(store, alternate.proposed_pack_ref)
        assert old_payload["metadata"]["title"] == new_payload["metadata"]["title"] == _TITLE
        assert ordinary.proposed_pack_ref != alternate.proposed_pack_ref

    assurance_manifest = store.get_manifest(readback.assurance_ref)
    selected_inputs = list(assurance_manifest.inputs)
    remove = next(edge for edge in selected_inputs if edge.role == "source_rendition")
    selected_inputs.remove(remove)
    forged = store.put_json(
        load_core_json_artifact(store, readback.assurance_ref),
        PutOptions(
            kind=assurance_manifest.kind,
            media_type=assurance_manifest.media_type,
            schema=assurance_manifest.artifact_schema,
            producer=assurance_manifest.producer,
            inputs=selected_inputs,
        ),
        return_selected_profile=True,
    )
    assert forged.artifact_id == readback.assurance_ref.artifact_id
    assert forged.manifest_profile_sha256 != readback.assurance_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="rendition_source_inventory_binding_mismatch"):
        read_source_rendition_assurance(store, forged, trust=source.trust)
    wrong_trust = source.trust.model_copy(
        update={"reviewer_public_key_pem": source.source_key.public_pem().decode()}
    )
    with pytest.raises(ValueError, match="legal_corpus_"):
        read_legal_edition_comparison(store, exact_ref, trust=wrong_trust)

    retention_corpus = execute_legal_corpus_review(
        store,
        review_request.model_copy(update={"action_ids": ("retain_records",)}),
        trust=source.trust,
    )
    revocable = run_source_rendition_assurance(store, retention_corpus, trust=source.trust)
    assert (
        read_source_rendition_assurance(store, revocable, trust=source.trust).coverage
        == "complete_candidate"
    )
    revoke_assurance(store, revocable, reason="local proof withdrawn", trust=source.trust)
    with pytest.raises(ValueError, match="assurance_revoked"):
        read_source_rendition_assurance(
            FileSystemCAS(tmp_path / "cas"), revocable, trust=source.trust
        )
    assert (
        read_source_rendition_assurance(store, readback.assurance_ref, trust=source.trust).coverage
        == "complete_candidate"
    )

    for label, selected, output in (
        ("standard", request, readback),
        ("missing-exception", limited_request, limited),
        ("same-title", hidden_request, hidden),
    ):
        _write(tmp_path / f"{label}.request.json", selected)
        _write(tmp_path / f"{label}.selected.json", output.comparison_ref)
    _write(tmp_path / "trust.json", source.trust)
    _write(tmp_path / "missing-source-edge.selected.json", forged)
    _write(tmp_path / "wrong-trust.json", wrong_trust)
    (tmp_path / "independent-oracle.json").write_text(
        json.dumps(
            {
                "standard": expected,
                "same-title": hidden_expected,
                "missing_exception_control": {
                    "supplied_rules": expected,
                    "limited_action": "transfer",
                },
            },
            indent=2,
        )
        + "\n"
    )


def test_non_boolean_expression_remains_open() -> None:
    case = _cases()[0]
    pack = NormPack(
        pack_id="non-boolean",
        jurisdiction="TEST",
        norms=[
            NormRule(
                norm_id="performative",
                description="Reject a numeric truthiness result.",
                rule_type=RuleType.OBLIGATION,
                backend_refs=["expr_ast"],
                backend_metadata={"must": "fields"},
            )
        ],
    )
    outcome = evaluate_legal_edition_case(pack, case)
    assert outcome.status == "conditional"
    assert outcome.limitations == ("performative:expression_unresolved",)
