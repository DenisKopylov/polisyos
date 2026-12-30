"""Challenge selected design and legislative repairs with source and outcome oracles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import combinations
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts import SimulationResultRef
from polisyos.data_forge.read_api.legal import LegalCitationTarget, LegalSourceScope
from polisyos.fabric.ingestion.source_rights import SourceHolder, SourceRecipient
from polisyos.foundry.execute import admit_execution_source, execute
from polisyos.ir import NormPack, NormRef, NormRule
from polisyos.ir.loading import CitationRef, DocumentRef
from polisyos.lex import (
    LegalEditionCase,
    LegalEditionComparisonRequest,
    compare_legal_editions,
    read_legal_edition_comparison,
)
from polisyos.lex.legal_evaluation.edition_comparison import LegalEditionBranch
from polisyos.lex.normpack.corpus_review import (
    LegalCorpusAction,
    LegalCorpusDependency,
    LegalCorpusProfile,
    LegalCorpusRequirement,
    LegalCorpusReviewRequest,
    execute_legal_corpus_review,
)
from polisyos.runtime.quality.legal_amendment_search import (
    _KIND,
    _LEGACY_PRODUCER,
    _LEGACY_SCHEMA,
    _PREVIOUS_PRODUCER,
    _PREVIOUS_SCHEMA,
    LegalAmendmentSearchRead,
    LegalAmendmentSearchRequest,
    LegalNormAmendment,
    LegalProjectEdit,
    LegalSearchPriorities,
    ProjectActionEdit,
    _alternatives,
    _basis,
    _comparison_source_limitations,
    _evaluate_stage,
    _legacy_plan_window,
    _outcomes,
    _plans,
    _SearchRecord,
    execute_legal_amendment_search,
    legal_amendment_rule_digest,
    read_legal_amendment_search,
)
from tests._helpers.legal_corpus_review import LegalCorpusSourceFixture, instant
from tests._helpers.program_graph_tax_subsidy_input import (
    prepare_program_graph_tax_subsidy_input_case,
)
from tests.integration.foundry.test_program_graph_ordered_composition import (
    _compile_arm,
    _graph_ref,
    _request,
)

if TYPE_CHECKING:
    from polisyos.lex import LegalCorpusTrust

pytestmark = pytest.mark.integration

_NOW = date(2027, 1, 10)
_EXPIRES = _NOW + timedelta(days=2)
_EXCEPTION = _NOW + timedelta(days=4)
_CERTIFICATION = _NOW + timedelta(days=5)
_END = _NOW + timedelta(days=6)
_DAYS = (_NOW, _EXPIRES, _EXCEPTION, _CERTIFICATION)
_ACTIONS = ("a", "b")
_GROUPS = ("resident", "cross_border")


def _ordered_foundry(tmp_path: Path) -> tuple[FileSystemCAS, SimulationResultRef, str]:
    # The acceptance run uses the exact predecessor arm. The test also runs standalone.
    predecessor = os.environ.get("POLICYOS_L08_L07_02_PROOF")
    if predecessor:
        proof_file = Path(predecessor)
        proof = json.loads(proof_file.read_text(encoding="utf-8"))["a_then_b"]
        copied = shutil.copytree(proof_file.parent / "cas", tmp_path / "cas")
        store = FileSystemCAS(copied)
        ref = SimulationResultRef.model_validate(proof["result"]["simulation_result_ref"])
        basis = admit_execution_source(store, ref).basis
        assert basis is not None
        assert basis.program_graph_ref.model_dump(mode="json") == proof["graph_ref"]
        assert proof["fresh_readback"]["income"] == [140.625, 250.0]
        return store, ref, sha256(proof_file.read_bytes()).hexdigest()
    store = FileSystemCAS(tmp_path / "cas")
    case = prepare_program_graph_tax_subsidy_input_case(
        tmp_path,
        opening_balance_usd=1000,
        store=store,
    )
    _, compiled = _compile_arm(case, "a_then_b", _ACTIONS)
    assert compiled.ok and compiled.exec_plan_ref
    result = execute(store, _request(case, compiled.exec_plan_ref, _graph_ref(compiled), None))
    assert result.ok and result.simulation_result_ref
    return store, result.simulation_result_ref, "reproduced_ordered_owner_entry"


def _edition(
    tmp_path: Path,
    store: FileSystemCAS,
    *,
    hidden: bool,
) -> tuple[LegalCorpusSourceFixture, ArtifactRef, dict[str, NormRule]]:
    tmp_path.mkdir()
    source = LegalCorpusSourceFixture(
        store=store,
        path=tmp_path,
        scope=LegalSourceScope(
            domain="fictional_project_review",
            jurisdiction="TEST",
            territory="zone_a",
            population="programme_subjects",
            purpose="legal-corpus-review",
            audience="local-review",
        ),
        holder=SourceHolder(
            issuer_id="fixture-archive", tenant_id="fixture-publisher", cell_id="archive"
        ),
        recipient=SourceRecipient(tenant_id="local-research", cell_id="review", subject="analyst"),
    )
    items = [
        ("statute", "statute", "The statute permits two fields until the dated exception opens."),
        ("instruction", "internal", "The remote instruction requires the third field."),
        ("agreement", "interagency", "The cross-border agreement ends before the exception opens."),
        ("exception", "delegated", "The statutory exception opens on 14 January."),
    ]
    if hidden:
        items.append(
            (
                "certification",
                "delegated",
                "Renewal depends on territorial certification beginning 15 January.",
            )
        )
    owners = {
        "statute": "legislature",
        "instruction": "agency",
        "agreement": "agreement_parties",
        "exception": "administrator",
        "certification": "regional_reviewer",
    }
    criteria = {
        "statute": f"fields <= 2 or date_iso >= '{_EXCEPTION}'",
        "instruction": "fields >= 3",
        "agreement": f"date_iso < '{_EXPIRES}'",
        "exception": "reviewed",
        "certification": "False",
    }
    rules = {}
    versions = {}
    inventories = []
    case_prefix = "hidden" if hidden else "selected"
    for name, level, quote in items:
        provision = f"section-{name}"
        label = f"{case_prefix}-{name}"
        dependencies = ()
        if name == "statute":
            dependencies = (
                LegalCorpusDependency(
                    requirement_id="exception",
                    kind="exception",
                    effective_from=_EXCEPTION,
                ),
            )
            if hidden:
                dependencies = (
                    *dependencies,
                    LegalCorpusDependency(
                        requirement_id="certification",
                        kind="delegation",
                        effective_from=_CERTIFICATION,
                    ),
                )
        version = source.version(
            label,
            target=LegalCitationTarget(
                act_id=f"fiction-{name}", version_id="v1", provision_id=provision, language="en"
            ),
            level=level,
            quote=quote,
            starts=_NOW,
            known=_NOW - timedelta(days=10),
            dependencies=dependencies,
        )
        if name in {"exception", "certification"}:
            opens = _EXCEPTION if name == "exception" else _CERTIFICATION
            selector = f"route == 'remote' and date_iso >= '{opens}'"
        else:
            selector = "route == 'remote'"
        rules[name] = NormRule(
            norm_id=name,
            rule_type="obligation",
            description=quote,
            provision_refs=[
                NormRef(
                    provision_id=provision,
                    citations=[
                        CitationRef(
                            doc=DocumentRef(
                                doc_id=version.target.act_id,
                                doc_version_id=version.target.version_id,
                                doc_version_ref=str(
                                    source.attestations[label].source_ref.artifact_id
                                ),
                            ),
                            locator=source.attestations[label].span.locator,
                            text_hash="sha256:" + sha256(quote.encode("utf-8")).hexdigest(),
                            evidence_ref=str(version.relation_ref.artifact_id),
                        )
                    ],
                )
            ],
            backend_refs=["expr_ast"],
            backend_metadata={
                "when": selector,
                "must": criteria[name],
                "competent_owner": owners[name],
            },
        )
        versions[name] = version
        inventories.append(
            LegalCorpusRequirement(
                requirement_id=name,
                level=level,
                versions=(version,),
            )
        )
    profile_ref = source.sign_profile(
        LegalCorpusProfile(
            profile_id=source.trust.source_trust.profile_id,
            reviewer_id=source.trust.reviewer_id,
            scope=source.scope,
            actions=tuple(
                LegalCorpusAction(
                    action_id=action,
                    requirements=("statute", "instruction", "agreement"),
                )
                for action in _ACTIONS
            ),
            requirements=tuple(inventories),
        )
    )
    corpus_ref = execute_legal_corpus_review(
        store,
        LegalCorpusReviewRequest(
            profile_ref=profile_ref,
            relation_refs=tuple(item.relation_ref for item in versions.values()),
            start=_NOW,
            end=_END,
            knowledge_cutoff=instant(_NOW),
        ),
        trust=source.trust,
    )

    def persist_pack(label: str, ordered: list[NormRule]) -> ArtifactRef:
        pack = NormPack(
            pack_id=label,
            jurisdiction=source.scope.jurisdiction,
            effective_date=_NOW.isoformat(),
            norms=ordered,
        )
        return store.put_json(
            pack.model_dump(mode="json"),
            PutOptions(
                kind="lex.norm_pack",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.ir.NormPack", version="1.0"),
                inputs=[
                    input_ref_from_artifact_ref(item.relation_ref, role="selected_legal_relation")
                    for item in versions.values()
                ],
            ),
            return_selected_profile=True,
        )

    alternate = rules["agreement"].model_copy(
        update={
            "backend_metadata": {
                **rules["agreement"].backend_metadata,
                "must": f"date_iso < '{_END}'",
            }
        }
    )
    original = persist_pack(f"{case_prefix}_original", list(rules.values()))
    proposed = persist_pack(
        f"{case_prefix}_interpretation",
        [alternate if rule.norm_id == "agreement" else rule for rule in rules.values()],
    )
    ref = compare_legal_editions(
        store,
        LegalEditionComparisonRequest(
            corpus_ref=corpus_ref,
            branches=(
                LegalEditionBranch(
                    branch_id="selected_text",
                    baseline_pack_ref=original,
                    proposed_pack_ref=proposed,
                ),
            ),
            cases=tuple(
                LegalEditionCase(
                    case_id=f"{action}_{group}_{(day - _NOW).days}",
                    date=day,
                    action_id=action,
                    group_id=group,
                    facts={"route": "remote", "fields": 3, "reviewed": True},
                )
                for day in _DAYS
                for action in _ACTIONS
                for group in _GROUPS
            ),
        ),
        trust=source.trust,
    )
    return source, ref, rules


def _menu(
    comparison: ArtifactRef,
    execution: SimulationResultRef,
    rules: dict[str, NormRule],
    *,
    hidden: bool,
) -> LegalAmendmentSearchRequest:
    amendments = [
        (
            "relax_instruction",
            "instruction",
            "fields >= 2",
            _EXPIRES,
            1,
            "Allow two fields in the remote instruction.",
        ),
        (
            "renew_agreement",
            "agreement",
            f"date_iso < '{_END}'",
            _EXCEPTION,
            3,
            "Renew the agreement through the selected delivery window.",
        ),
    ]
    if hidden:
        amendments.append(
            (
                "verify_territory",
                "certification",
                "reviewed",
                _CERTIFICATION,
                2,
                "Require the territorial verification receipt before any remote renewal.",
            )
        )

    def revise(
        name: str,
        norm: str,
        must: str,
        when: date,
        load: int,
        text: str,
    ) -> LegalNormAmendment:
        rule = rules[norm]
        refs = ["section-certification"] if hidden and norm == "agreement" else []
        edited = rule.model_copy(
            update={
                "description": text,
                "backend_metadata": {
                    **rule.backend_metadata,
                    "must": must,
                    "reference_provision_ids": refs,
                },
            }
        )
        return LegalNormAmendment(
            amendment_id=name,
            prior_rule_sha256=legal_amendment_rule_digest(rule),
            replacement=edited,
            proposed_effective_date=when,
            institutional_load=load,
            competent_owner=rule.backend_metadata["competent_owner"],
            requires_amendment_ids=("renew_agreement",) if name == "verify_territory" else (),
            excludes_amendment_ids=("verify_territory",)
            if hidden and name == "relax_instruction"
            else (),
        )

    def project(name: str, path: str, load: int) -> LegalProjectEdit:
        return LegalProjectEdit(
            edit_id=name,
            institutional_load=load,
            interventions=tuple(
                ProjectActionEdit(
                    intervention_id=action,
                    prior_param_values={"rate": Decimal("0.25")}
                    if action == "b" and path == "local"
                    else {},
                    next_param_values={"rate": Decimal("0.125")}
                    if action == "b" and path == "local"
                    else {},
                    prior_legal_facts={"route": "remote", "fields": 3},
                    next_legal_facts={"route": path, "fields": 2},
                )
                for action in _ACTIONS
            ),
        )

    return LegalAmendmentSearchRequest(
        edition_comparison_ref=comparison,
        branch_id="selected_text",
        base_execution_ref=execution,
        start_date=_NOW,
        project_owner="programme_manager",
        project_edits=(project("local_two", "local", 1), project("remote_two", "remote", 0)),
        norm_amendments=tuple(revise(*item) for item in amendments),
        priorities=LegalSearchPriorities(
            outcome_state_path="agents.income",
            outcome_unit="usd",
            outcome_quantum=Decimal("0.0625"),
            minimum_outcome=Decimal("350"),
            benefit_weight=1,
            delay_day_weight=100,
            independent_edit_weight=25,
            institutional_load_weight=10,
        ),
    )


def _planning_amendment(
    amendment_id: str,
    *,
    requires: tuple[str, ...] = (),
    excludes: tuple[str, ...] = (),
) -> LegalNormAmendment:
    return LegalNormAmendment(
        amendment_id=amendment_id,
        prior_rule_sha256="sha256:" + "a" * 64,
        replacement=NormRule(
            norm_id=f"rule_{amendment_id}",
            rule_type="obligation",
            description=f"Candidate rule for {amendment_id}.",
        ),
        proposed_effective_date=_NOW + timedelta(days=1),
        institutional_load=1,
        competent_owner="legal_owner",
        requires_amendment_ids=requires,
        excludes_amendment_ids=excludes,
    )


def test_plan_window_bounds_materialization_and_records_dependency_remainder() -> None:
    artifact_ref = ArtifactRef(
        artifact_id="sha256:" + "1" * 64,
        kind="fixture.selected_edition",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "2" * 64,
    )
    execution_ref = SimulationResultRef(
        artifact_id="sha256:" + "3" * 64,
        manifest_profile_sha256="sha256:" + "4" * 64,
    )
    request = LegalAmendmentSearchRequest(
        edition_comparison_ref=artifact_ref,
        branch_id="branch_a",
        base_execution_ref=execution_ref,
        start_date=_NOW,
        project_owner="programme_owner",
        project_edits=(),
        norm_amendments=(
            _planning_amendment("change_a", requires=("change_b",)),
            _planning_amendment("change_b", requires=("change_a",)),
            _planning_amendment("change_c", excludes=("change_b",)),
        ),
        priorities=LegalSearchPriorities(
            outcome_state_path="agents.income",
            outcome_unit="usd",
            outcome_quantum=Decimal("1"),
            minimum_outcome=Decimal("0"),
            benefit_weight=1,
            delay_day_weight=1,
            independent_edit_weight=1,
            institutional_load_weight=1,
        ),
        max_alternatives=1,
    )

    window = _plans(request, limit=request.max_alternatives)

    assert tuple(plan.key for plan in window.checked) == ("law/change_c",)
    assert window.candidate_ids == ("law/change_c",)
    assert window.candidate_total == 2
    assert window.unexamined_count == 1
    assert len(window.candidate_menu_digest) == 71
    assert window.dependency_exclusion_counts == {
        "excluded:change_b": 2,
        "required:change_a": 2,
        "required:change_b": 2,
    }
    invalid_payload = request.model_dump(mode="python")
    invalid_payload["norm_amendments"][0]["requires_amendment_ids"] = ("missing_change",)
    with pytest.raises(ValidationError, match="dependency_target_unbound"):
        LegalAmendmentSearchRequest.model_validate(invalid_payload)


def _oracle(hidden: bool) -> dict:
    opening = (Fraction(100), Fraction(200))
    after_a = (opening[0] * Fraction(9, 8), opening[1])
    incomes = [sum(after_a) * Fraction(5, 4), sum(after_a) * Fraction(9, 8)]
    choices = {"relax_instruction": (2, 1), "renew_agreement": (4, 3)}
    if hidden:
        choices["verify_territory"] = (5, 2)
    schedules = [()] + [
        combo for length in range(1, len(choices) + 1) for combo in combinations(choices, length)
    ]
    valid_paths = {}
    for combo in schedules:
        if hidden and (
            ("verify_territory" in combo and "renew_agreement" not in combo)
            or ("relax_instruction" in combo and "verify_territory" in combo)
        ):
            continue
        end = max((choices[change][0] for change in combo), default=0)
        law_path = "+".join(combo)
        for edit in (None, "local_two", "remote_two"):
            if not combo and edit is None:
                continue
            name = (
                f"mixed/{edit}/{law_path}"
                if edit and combo
                else f"project/{edit}"
                if edit
                else f"law/{law_path}"
            )
            begin = 0 if edit else end
            stages = []
            for day in (0, 2, 4, 5):
                if day < begin:
                    continue
                applied = {change for change in combo if choices[change][0] <= day}
                bridge = edit if not combo or day < end else None
                local = bridge == "local_two"
                counted_fields = 2 if bridge else 3
                legal = local or (
                    (counted_fields <= 2 or day >= 4)
                    and counted_fields >= (2 if "relax_instruction" in applied else 3)
                    and (day < 2 or "renew_agreement" in applied)
                    and (not hidden or day < 5 or "verify_territory" in applied)
                )
                refs_closed = not (
                    hidden and not local and "renew_agreement" in applied and day < 5
                )
                state = (
                    "candidate_blocked"
                    if not legal
                    else "candidate_eligible"
                    if refs_closed and not applied
                    else "conditional"
                )
                stages.append(
                    (
                        day,
                        tuple(sorted(applied, key=lambda key: choices[key][0])),
                        bridge,
                        incomes[local],
                        state,
                    )
                )
            edit_count = len(combo) + (2 if edit else 0)
            load = sum(choices[change][1] for change in combo) + (edit == "local_two")
            states = [stage[4] for stage in stages]
            status = (
                "candidate_blocked"
                if "candidate_blocked" in states
                else "conditional"
                if "conditional" in states
                else "candidate_eligible"
            )
            valid_paths[name] = {
                "stages": stages,
                "status": status,
                "substantive_edits": edit_count,
                "load": load,
                "delay": begin,
                "end": end,
                "objective": int(stages[-1][3] * 16) - begin * 100 - edit_count * 25 - load * 10,
            }
    return valid_paths


def _check_oracle(output: LegalAmendmentSearchRead, *, hidden: bool) -> dict:
    oracle = _oracle(hidden)
    assert {row.alternative_id for row in output.alternatives} == oracle.keys()
    for row in output.alternatives:
        expected = oracle[row.alternative_id]
        assert (
            row.model_status,
            row.substantive_edits,
            row.institutional_load,
            row.delay_to_first_stage_days,
            (row.full_effect_date - _NOW).days,
            row.objective_points,
        ) == tuple(
            expected[key]
            for key in ("status", "substantive_edits", "load", "delay", "end", "objective")
        )
        assert [
            (
                (stage.date - _NOW).days,
                stage.active_amendment_ids,
                stage.project_edit_id,
                Fraction(stage.outcome),
                stage.model_status,
            )
            for stage in row.stages
        ] == expected["stages"]
    return oracle


def _new_process(
    store: FileSystemCAS,
    path: Path,
    trust: LegalCorpusTrust,
    flag: str,
    selected: Path,
) -> LegalAmendmentSearchRead:
    trust_file = path / "trust.json"
    trust_file.write_text(trust.model_dump_json(), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "compare-legal-amendments",
            "--cas-root",
            str(store.root),
            "--trust",
            str(trust_file),
            flag,
            str(selected),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return LegalAmendmentSearchRead.model_validate_json(result.stdout)


def _without_optimality(store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    selected = load_core_json_artifact(store, ref)
    selected.pop("optimization_receipt")
    manifest = store.get_manifest(ref)
    return store.put_json(
        selected,
        PutOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=list(manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _legacy_record_copy(
    store: FileSystemCAS,
    ref: ArtifactRef,
    trust: LegalCorpusTrust,
) -> ArtifactRef:
    """Persist the historical v1 wire shape to exercise its limited readback."""
    record = _SearchRecord.model_validate(load_core_json_artifact(store, ref))
    payload = record.model_dump(mode="json")
    payload["optimization_receipt"] = None
    request_data = payload["request"]
    for amendment in request_data["norm_amendments"]:
        amendment.pop("requires_amendment_ids", None)
        amendment.pop("excludes_amendment_ids", None)
        amendment.pop("initiator_authority_ref", None)
    legacy_request = LegalAmendmentSearchRequest.model_validate(request_data)
    basis = _basis(store, legacy_request, trust, legacy_record=True)
    window = _plans(legacy_request, limit=legacy_request.max_alternatives)
    measured = _outcomes(store, legacy_request, basis, record.executions)
    baseline = _evaluate_stage(legacy_request, basis, legacy_request.start_date, None, (), measured)
    alternatives = _alternatives(
        legacy_request, basis, window.checked, measured, authority_review=False
    )
    payload["request"] = legacy_request.model_dump(mode="json")
    payload["baseline"] = baseline.model_dump(mode="json")
    payload["alternatives"] = [item.model_dump(mode="json") for item in alternatives]
    for key in (
        "search_menu_contract",
        "search_candidate_menu_ids",
        "search_candidate_menu_total",
        "search_candidate_menu_digest",
        "search_dependency_exclusion_counts",
        "search_dependency_exclusions",
        "search_considered_alternative_ids",
        "search_unexamined_alternative_ids",
        "search_unexamined_alternative_count",
        "search_elapsed_ms",
        "search_stop_reason",
    ):
        payload.pop(key, None)
    for alternative in payload["alternatives"]:
        for revision in alternative["amendments"]:
            revision.pop("requires_amendment_ids", None)
            revision.pop("excludes_amendment_ids", None)
            revision.pop("initiator_authority_ref", None)
            revision.pop("initiator_authority_status", None)
    manifest = store.get_manifest(ref)
    return store.put_json(
        payload,
        PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=_LEGACY_SCHEMA,
            producer=_LEGACY_PRODUCER,
            inputs=list(manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def _previous_record_copy(store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
    """Rebuild the historical v1.1 exhaustive-menu receipt for compatibility coverage."""
    record = _SearchRecord.model_validate(load_core_json_artifact(store, ref))
    payload = record.model_dump(mode="json")
    checked, candidate_ids, remaining_ids, exclusions = _legacy_plan_window(
        record.request, limit=record.request.max_alternatives
    )
    for key in (
        "search_menu_contract",
        "search_candidate_menu_total",
        "search_candidate_menu_digest",
        "search_dependency_exclusion_counts",
        "search_unexamined_alternative_count",
    ):
        payload.pop(key, None)
    payload["search_candidate_menu_ids"] = candidate_ids
    payload["search_dependency_exclusions"] = exclusions
    payload["search_considered_alternative_ids"] = tuple(plan.key for plan in checked)
    payload["search_unexamined_alternative_ids"] = remaining_ids
    payload["search_stop_reason"] = (
        "all_candidates_checked" if not remaining_ids else "alternative_budget_exhausted"
    )
    manifest = store.get_manifest(ref)
    return store.put_json(
        payload,
        PutOptions(
            kind=_KIND,
            media_type="application/json",
            schema=_PREVIOUS_SCHEMA,
            producer=_PREVIOUS_PRODUCER,
            inputs=list(manifest.inputs),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def test_selected_legal_paths_match_independent_oracle_and_cutoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, execution, predecessor_digest = _ordered_foundry(tmp_path)
    try:
        checked = {}
        stops = []
        for hidden in (False, True):
            name = "hidden" if hidden else "selected"
            source, edition, rules = _edition(tmp_path / name, store, hidden=hidden)
            if not hidden:
                comparison = read_legal_edition_comparison(store, edition, trust=source.trust)
                first_row = comparison.rows[0]
                limited_row = type(first_row).model_validate(
                    {
                        **first_row.model_dump(mode="python"),
                        "history_coverage": "limited",
                        "history_limitations": ("baseline_relation_missing",),
                        "open_source_requirements": ("proposed_current_gap",),
                        "source_coverage": "limited",
                        "candidate_disposition": "conditional",
                        "effect_assessment": "conditional",
                        "changed_action_sets": (),
                        "observed_changed_action_sets": ("allowed", "forbidden"),
                        "effect_limitations": ("baseline_relation_missing",),
                    }
                )
                limited_comparison = comparison.model_copy(
                    update={
                        "rows": (limited_row, *comparison.rows[1:]),
                        "conditional_effect_count": 1,
                        "conditional_effect_case_ids": (first_row.case_id,),
                    }
                )
                baseline_limitations = _comparison_source_limitations(
                    limited_comparison, "selected_text", "baseline"
                )
                proposed_limitations = _comparison_source_limitations(
                    limited_comparison, "selected_text", "proposed"
                )
                assert baseline_limitations[first_row.case_id] == ("baseline_relation_missing",)
                assert proposed_limitations[first_row.case_id] == ("proposed_current_gap",)
            request = _menu(edition, execution, rules, hidden=hidden)
            request_file = tmp_path / f"{name}-request.json"
            request_file.write_text(request.model_dump_json(), encoding="utf-8")
            output = _new_process(store, source.path, source.trust, "--request", request_file)
            ref_file = tmp_path / f"{name}-selected-ref.json"
            ref_file.write_text(output.result_ref.model_dump_json(), encoding="utf-8")
            fresh = _new_process(store, source.path, source.trust, "--read", ref_file)
            assert fresh == output
            legacy_ref = _legacy_record_copy(store, output.result_ref, source.trust)
            legacy_read = read_legal_amendment_search(store, legacy_ref, trust=source.trust)
            assert legacy_read.legacy_reconciliation_status == "legacy_authority_unverified"
            assert legacy_read.objective_bound_status == "legacy_unreconciled"
            assert legacy_read.optimization_status == "best_found"
            assert legacy_read.objective_upper_bound is None
            assert legacy_read.search_elapsed_ms is None
            assert legacy_read.search_stop_reason is None
            legacy_amendment_paths = tuple(
                item for item in legacy_read.alternatives if item.amendments
            )
            assert legacy_amendment_paths
            assert all(
                item.model_status in {"candidate_blocked", "conditional"}
                for item in legacy_amendment_paths
            )
            legacy_amendment_path = next(
                item for item in legacy_amendment_paths if item.model_status == "conditional"
            )
            assert legacy_amendment_path.model_status == "conditional"
            assert any(
                "legacy_initiator_authority_not_independently_verified" in limitation
                for stage in legacy_amendment_path.stages
                for values in stage.limitations_by_case.values()
                for limitation in values
            )
            assert output.baseline.model_status == "candidate_blocked"
            assert output.baseline.outcome == Decimal("390.625")
            assert output.transition_horizon_start == _NOW
            assert output.transition_horizon_end == _DAYS[-1]
            assert output.search_budget == request.max_alternatives
            assert output.search_stop_reason == "all_candidates_checked"
            assert output.search_elapsed_ms is not None and output.search_elapsed_ms >= 0
            assert output.objective_bound_status == "selected_menu_optimum"
            assert output.candidate_menu_ids == output.considered_alternative_ids
            oracle = _check_oracle(output, hidden=hidden)
            assert output.candidate_menu_total == len(oracle)
            assert output.unexamined_alternative_count == 0
            assert output.unexamined_id_status == "exact"
            assert output.candidate_menu_digest is not None
            winner = "project/local_two"
            assert output.chosen_id == winner
            assert output.optimization_status == "proved_on_selected_menu"
            assert output.objective_upper_bound == oracle[winner]["objective"]
            chosen = next(item for item in output.alternatives if item.alternative_id == winner)
            assert chosen.next_owner == "programme_manager"
            assert chosen.amendments == ()
            joint_id = "mixed/local_two/renew_agreement" + ("+verify_territory" if hidden else "")
            joint = next(item for item in output.alternatives if item.alternative_id == joint_id)
            assert joint.model_status == "conditional"
            assert joint.amendments[0].competent_owner == "agreement_parties"
            assert joint.amendments[0].initiator_authority_status == "not_supplied"
            assert joint.stages[-1].authority_basis == "hypothetical_not_enacted"
            assert any(
                "initiator_authority_reference_not_supplied" in limitation
                for values in joint.stages[-1].limitations_by_case.values()
                for limitation in values
            )
            assert joint.amendments[0].source_quotes == (
                "The cross-border agreement ends before the exception opens.",
            )
            assert chosen.stages[0].program_graph_ref != output.baseline.program_graph_ref
            assert "current_legal_permission" in fresh.may_not_use_for
            if hidden:
                assert joint.amendments[0].new_reference_provisions == ("section-certification",)
                assert len(joint.stages[-1].reference_order_by_case) == 4
                for order in joint.stages[-1].reference_order_by_case.values():
                    assert order.index("certification") < order.index("agreement")
                assert output.dependency_exclusions == {}
                assert output.dependency_exclusion_counts["excluded:verify_territory"] > 0
                held = next(
                    item
                    for item in output.alternatives
                    if item.alternative_id == "law/renew_agreement"
                )
                assert held.stages[0].model_status == "conditional"
                assert len(held.stages[0].open_references) == 4
            stripped = _without_optimality(store, output.result_ref)
            stripped_read = read_legal_amendment_search(store, stripped, trust=source.trust)
            assert stripped_read.chosen_id == winner
            assert stripped_read.optimization_status == "best_found"
            assert stripped_read.objective_upper_bound is None
            assert stripped_read.objective_bound_status == "not_established"
            assert stripped_read.unexamined_alternative_ids == ()
            limited = request.model_copy(update={"max_alternatives": 1})
            limited_ref = execute_legal_amendment_search(store, limited, trust=source.trust)
            cutoff = read_legal_amendment_search(store, limited_ref, trust=source.trust)
            assert cutoff.chosen_id == "project/local_two"
            assert cutoff.optimization_status == "best_found"
            assert cutoff.optimization_receipt is None and cutoff.objective_upper_bound is None
            assert cutoff.candidate_menu_total == len(oracle)
            assert cutoff.unexamined_alternative_count == len(oracle) - 1
            assert cutoff.unexamined_alternative_ids == ()
            assert cutoff.search_unexamined_alternative_ids is None
            assert cutoff.unexamined_id_status == "not_materialized"
            assert cutoff.candidate_menu_ids == ("project/local_two",)
            assert cutoff.considered_alternative_ids == ("project/local_two",)
            assert cutoff.search_stop_reason == "alternative_budget_exhausted"
            assert cutoff.search_budget == 1
            if hidden:
                assert joint_id not in cutoff.candidate_menu_ids
                assert cutoff.unexamined_alternative_count > 0
            previous_cutoff_ref = _previous_record_copy(store, limited_ref)
            previous_cutoff = read_legal_amendment_search(
                store, previous_cutoff_ref, trust=source.trust
            )
            assert previous_cutoff.unexamined_id_status == "exact"
            assert previous_cutoff.candidate_menu_total == len(previous_cutoff.candidate_menu_ids)
            assert len(previous_cutoff.unexamined_alternative_ids) == len(oracle) - 1
            corrupted_record = load_core_json_artifact(store, limited_ref)
            corrupted_record["search_candidate_menu_digest"] = "sha256:" + "f" * 64
            limited_manifest = store.get_manifest(limited_ref)
            corrupted_ref = store.put_json(
                corrupted_record,
                PutOptions(
                    kind=_KIND,
                    media_type="application/json",
                    schema=limited_manifest.artifact_schema,
                    producer=limited_manifest.producer,
                    inputs=list(limited_manifest.inputs),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
            with pytest.raises(ValueError, match="search_menu_denominator_changed"):
                read_legal_amendment_search(store, corrupted_ref, trust=source.trust)
            wrong_edit = request.norm_amendments[0].model_copy(
                update={"competent_owner": "local_vendor"}
            )
            with pytest.raises(ValueError, match="legal_amendment_exact_rule_owner_or_change"):
                execute_legal_amendment_search(
                    store,
                    request.model_copy(update={"norm_amendments": (wrong_edit,)}),
                    trust=source.trust,
                )
            if not hidden:
                retimed_amendment = request.norm_amendments[0].model_copy(
                    update={"proposed_effective_date": _CERTIFICATION}
                )
                retimed_request = request.model_copy(
                    update={
                        "norm_amendments": (
                            retimed_amendment,
                            *request.norm_amendments[1:],
                        ),
                        "max_alternatives": 4,
                    }
                )
                retimed_ref = execute_legal_amendment_search(
                    store, retimed_request, trust=source.trust
                )
                retimed_read = read_legal_amendment_search(store, retimed_ref, trust=source.trust)
                original_relax = next(
                    item
                    for item in output.alternatives
                    if item.alternative_id == "law/relax_instruction"
                )
                retimed_relax = next(
                    item
                    for item in retimed_read.alternatives
                    if item.alternative_id == "law/relax_instruction"
                )
                assert original_relax.stages[0].date == _EXPIRES
                assert retimed_relax.stages[0].date == _CERTIFICATION
                assert retimed_relax.amendments[0].proposed_effective_date == _CERTIFICATION
                assert retimed_relax.stages[0].authority_basis == "hypothetical_not_enacted"
            checked[name] = {
                "request": request.model_dump(mode="json"),
                "fresh_read": fresh.model_dump(mode="json"),
                "cutoff": cutoff.model_dump(mode="json"),
                "optimization_proof_removed": stripped_read.model_dump(mode="json"),
                "independent_oracle": oracle,
            }
            if not hidden:
                from ortools.linear_solver import pywraplp

                def stop_before_optimum(
                    solver: pywraplp.Solver, parameters: pywraplp.MPSolverParameters
                ) -> int:
                    gap = parameters.GetDoubleParam(pywraplp.MPSolverParameters.RELATIVE_MIP_GAP)
                    assert gap == 0.0
                    stops.append(solver.InterruptSolve())
                    return pywraplp.Solver.NOT_SOLVED

                with monkeypatch.context() as control:
                    control.setattr(pywraplp.Solver, "Solve", stop_before_optimum)
                    interrupted_ref = execute_legal_amendment_search(
                        store,
                        request,
                        trust=source.trust,
                    )
                    interrupted = read_legal_amendment_search(
                        store,
                        interrupted_ref,
                        trust=source.trust,
                    )
                assert len(stops) == 1
                assert interrupted.optimization_receipt is not None
                assert interrupted.optimization_receipt.status == "timeout"
                assert interrupted.optimization_status == "best_found"
                assert interrupted.chosen_id == winner
                assert interrupted.objective_upper_bound is None
                checked[name]["optimizer_interrupted"] = interrupted.model_dump(mode="json")
        (tmp_path / "legal-amendment-proof.json").write_text(
            json.dumps(
                {"L07.02_proof_sha256": predecessor_digest, "variants": checked},
                ensure_ascii=False,
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
