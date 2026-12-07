"""Repository-semantic tests for DS11 trust-claim posture tooling."""

from __future__ import annotations

import importlib
import json
import shutil
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
import yaml

from polisyos.runtime.quality.claim_registry import (
    REPORT_KIND,
    SCHEMA_VERSION,
    RuntimeClaimRegistry,
    RuntimeClaimRegistryEntry,
    build_runtime_claim_registry,
)
from tools.lib import fs as filesystem

REPO_ROOT = Path(__file__).resolve().parents[3]
FROZEN_AS_OF = date(2026, 9, 17)
IDENTITY_PATH = "docs/system-design-decisions/policyos-identity-and-custody-boundary.md"
DEBT_REGISTER_PATH = "docs/plans/active/DEBT-REGISTER.md"
A11Y_PATH = "docs/compliance/A11Y_AUDIT_2026Q2.md"
PAGE_RECEIPT_PATH = "docs/plans/active/atlas-slices/receipts/ds11-page-a11y-base"
GENERATED_MANIFEST_PATH = "architecture/generated_artifacts.toml"


def _owner(module_name: str) -> Any:
    """Load one required C01 owner or fail at the intended missing seam."""
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name or (
            exc.name is not None and module_name.startswith(f"{exc.name}.")
        ):
            pytest.fail(f"C01 owner module is absent: {module_name}")
        raise


def _sources() -> Any:
    return _owner("tools.quality.validation.trust_claim_posture_sources")


def _checker() -> Any:
    return _owner("tools.quality.validation.check_trust_claim_posture")


def _rebind_payload_digest(payload: dict[str, object]) -> dict[str, object]:
    digest_payload = {key: value for key, value in payload.items() if key != "payload_digest"}
    payload["payload_digest"] = (
        "sha256:"
        + sha256(
            json.dumps(
                digest_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    )
    return payload


def _rebind_root_digests(payload: dict[str, object]) -> dict[str, object]:
    members = payload["admitted_sources"]
    assert isinstance(members, list)
    payload["source_set_digest"] = (
        "sha256:"
        + sha256(
            json.dumps(
                [(item["path"], item["content_digest"]) for item in members],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    )
    return _rebind_payload_digest(payload)


def _copy_compiler_inputs(destination: Path, *, full_source: bool = False) -> None:
    source_root = REPO_ROOT / "src"
    target_source = destination / "src"
    if full_source:
        shutil.copytree(source_root, target_source)
    else:
        probe = target_source / "polisyos/example.py"
        probe.parent.mkdir(parents=True)
        probe.write_text(
            '"""Scratch posture source."""\n\n'
            "class ExampleClaim:\n"
            '    authoritative_for = ("example_claim",)\n'
            '    may_not_use_for = ("publication_authority",)\n',
            encoding="utf-8",
        )
    identity = destination / IDENTITY_PATH
    identity.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / IDENTITY_PATH, identity)
    debt_register = destination / DEBT_REGISTER_PATH
    debt_register.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / DEBT_REGISTER_PATH, debt_register)


def _runtime_registry_with_unverified_legal_norm(binding_ref: str) -> dict[str, object]:
    """Build a full-axis runtime candidate carrying the current legal-relation refusal."""
    return build_runtime_claim_registry(
        claims=[
            {
                "claim_id": "runtime-final-claim",
                "claim_family": "recommendation",
                "major": True,
                "text": "Bind a runtime-only final claim to its complete evidence axes.",
                "scenario_requirement_refs": ["scenario.req.credit_support"],
                "data_refs": ["source.msme_panel"],
                "selected_norm_refs": ["norm.ua.credit_guarantee"],
                "rejected_norm_refs": ["norm.ua.unrelated"],
                "method_output_refs": ["foundry.did.msme_survival"],
                "portfolio_refs": ["portfolio.rec_credit_guarantee"],
                "argument_refs": ["argument.rec_credit_guarantee"],
                "warrant_refs": ["warrant.rec_credit_guarantee"],
                "rebuttal_refs": ["rebuttal.rec_credit_guarantee"],
                "counter_evidence_refs": ["counter.rec_credit_guarantee"],
                "limitation_refs": ["limitation.rec_credit_guarantee"],
                "accepted_deficit_refs": [binding_ref],
                "assumption_gate_refs": ["assumption-gate.runtime-final-claim"],
                "independence_refs": ["independence.runtime-final-claim"],
                "synthesis_refs": ["synthesis.runtime-final-claim"],
                "scholar_deficit_refs": ["scholar-deficit.runtime-final-claim"],
                "objective_tradeoff_refs": ["objective-tradeoff.runtime-final-claim"],
                "uncertainty_refs": ["uncertainty.runtime-final-claim"],
                "numerical_semantics_refs": ["num-semantics.runtime-final-claim"],
                "monitoring_refs": ["monitoring.runtime-final-claim"],
                "specification_curve_refs": ["spec-curve.runtime-final-claim"],
                "claim_ref": "sha256:" + "d" * 64,
                "runtime_event_ref": "event://runtime_claim_registry/runtime-final-claim",
            }
        ],
        run_id="ds11-cc09-probe",
    )


def _test_pass_runtime_registry(binding_ref: str) -> dict[str, object]:
    """Build complete test data, not producer-verified authority."""
    # The validating producer currently refuses selected norms. This typed fixture
    # isolates the intake's pass-status route and is not a verified authority claim.
    entry = RuntimeClaimRegistryEntry(
        claim_id="runtime-final-claim",
        scenario_requirement_refs=("scenario.req.credit_support",),
        data_refs=("source.msme_panel",),
        selected_norm_refs=("norm.ua.credit_guarantee",),
        rejected_norm_refs=("norm.ua.unrelated",),
        method_output_refs=("foundry.did.msme_survival",),
        portfolio_refs=("portfolio.rec_credit_guarantee",),
        argument_refs=("argument.rec_credit_guarantee",),
        warrant_refs=("warrant.rec_credit_guarantee",),
        rebuttal_refs=("rebuttal.rec_credit_guarantee",),
        counter_evidence_refs=("counter.rec_credit_guarantee",),
        limitation_refs=("limitation.rec_credit_guarantee",),
        accepted_deficit_refs=(binding_ref,),
        assumption_gate_refs=("assumption-gate.runtime-final-claim",),
        legal_authority_record_refs=(),
        legal_authority_blocker_refs=(),
        uncertainty_refs=("uncertainty.runtime-final-claim",),
        baseline_refs=("baseline.runtime-final-claim",),
        alternative_refs=("alternative.runtime-final-claim",),
        comparison_refs=("comparison.runtime-final-claim",),
        blocker_refs=(),
        extra={
            "claim_family": "recommendation",
            "claim_ref": "sha256:" + "d" * 64,
            "runtime_event_ref": "event://runtime_claim_registry/runtime-final-claim",
        },
    )
    payload = RuntimeClaimRegistry(
        claims=(entry,),
        status="pass",
        issues=(),
        summary={
            "claim_count": 1,
            "major_claim_count": 1,
            "entry_count": 1,
            "issue_count": 0,
            "global_norm_ref_count": 0,
            "global_method_ref_count": 0,
            "generic_global_method_ref_count": 0,
            "selected_data_ref_count": 0,
        },
        registry_ref="runtime://ds11-cc09-test-only",
    ).to_dict()
    payload["registry_kind"] = REPORT_KIND
    return payload


def _write_accessibility_document(repo: Path) -> bytes:
    body = (
        b"# Accessibility Audit 2026 Q2\n"
        b"- Audit type: Internal pre-audit evidence packet and external audit handoff\n"
        b"- Audit status: Internal pre-audit complete\n"
        b"- Internal completion date: 2026-04-22\n"
        b"- External audit status: Scheduled for Q2 2026, vendor countersign pending\n"
        b"- Product under review: `@polisyos/runtime-dashboard@0.1.0`\n"
        b"- Evaluation scope: `policy-engine/apps/runtime-dashboard`\n"
        b"- Assessment owner: Denis Kopylov\n\n"
        b"It does not replace the planned third-party countersign.\n"
    )
    body_digest = sha256(body).hexdigest()
    selectors = {
        "audit_type": (
            "Internal pre-audit evidence packet and external audit handoff",
            "- Audit type: Internal pre-audit evidence packet and external audit handoff",
        ),
        "internal_pre_audit_status": (
            "Internal pre-audit complete",
            "- Audit status: Internal pre-audit complete",
        ),
        "source_as_of": ("2026-04-22", "- Internal completion date: 2026-04-22"),
        "external_countersign_status": (
            "Scheduled for Q2 2026, vendor countersign pending",
            "- External audit status: Scheduled for Q2 2026, vendor countersign pending",
        ),
        "product_under_review": (
            "@polisyos/runtime-dashboard@0.1.0",
            "- Product under review: `@polisyos/runtime-dashboard@0.1.0`",
        ),
        "evaluation_scope": (
            "policy-engine/apps/runtime-dashboard",
            "- Evaluation scope: `policy-engine/apps/runtime-dashboard`",
        ),
        "assessment_owner": ("Denis Kopylov", "- Assessment owner: Denis Kopylov"),
    }
    binding_lines = "\n".join(
        f"    {key}:\n      value: {json.dumps(value)}\n"
        f"      exact_text: {json.dumps(exact_text)}\n      occurrence: 1"
        for key, (value, exact_text) in selectors.items()
    )
    frontmatter = (
        "---\n"
        "ds11_projection_index:\n"
        "  schema_version: policyos.trust.document_projection_index.v1\n"
        f"  body_sha256: {body_digest}\n"
        "  bindings:\n"
        f"{binding_lines}\n"
        "  authoritative_for:\n"
        "    - purpose: historical_internal_accessibility_pre_audit\n"
        "      basis: [audit_type, internal_pre_audit_status, source_as_of]\n"
        "  may_not_use_for:\n"
        "    - purpose: current_accessibility_conformance\n"
        "      basis: [source_as_of]\n"
        "    - purpose: external_accessibility_certification\n"
        "      basis: [external_countersign_status]\n"
        "---\n"
    ).encode()
    path = repo / A11Y_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(frontmatter + body)
    return body


def _copy_page_receipt(repo: Path) -> Path:
    destination = repo / PAGE_RECEIPT_PATH
    shutil.copytree(REPO_ROOT / PAGE_RECEIPT_PATH, destination)
    return destination


def _write_generated_manifest(repo: Path) -> Path:
    for root in ("src", "tools", "architecture"):
        (repo / root).mkdir(parents=True, exist_ok=True)
    directory_contract = repo / "architecture/policies/directory_contracts.toml"
    directory_contract.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        REPO_ROOT / "architecture/policies/directory_contracts.toml",
        directory_contract,
    )
    path = repo / GENERATED_MANIFEST_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        """[generated_artifacts]
version = 1

[[family]]
id = "trust-claim-posture-register"
label = "Trust claim posture register"
owner = "team-architecture"
approval_owner = "team-architecture"
lifecycle = "generated_committed"
generator = "DS11 trust claim posture compiler write mode"
verifier = "DS11 trust claim posture checker and architecture guardrails"
promotion_target = "static trust posture artifact consumed by the public /trust surface"
stale_output_behavior = "fail"
source_of_truth = "tracked posture sources"
outputs = ["apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"]
regenerate_commands = ["uv run python tools/quality/validation/check_trust_claim_posture.py --repo-root . --write"]
commit_policy = "committed"
freshness_rule = "Regenerate on source change."
drift_gate = "automated"
workflow = "tools/quality/validation/check_trust_claim_posture.py"
check_cwd = "."
check_command = ["uv", "run", "python", "tools/quality/validation/check_trust_claim_posture.py", "--repo-root", ".", "--check"]
default_freshness_check = true
probe_input_roots = ["src", "tools", "architecture"]
probe_required_paths = ["architecture/policies/directory_contracts.toml"]
output_probe_command = ["uv", "run", "python", "tools/quality/validation/check_trust_claim_posture.py", "--repo-root", ".", "--write", "--output-root", "{output_root}"]
""",
        encoding="utf-8",
    )
    return path


def test_source_partition_matches_ast_and_tokenize_file_for_file() -> None:
    """Catch incomplete walks, count-only agreement, or hidden derivation disagreement."""
    sources = _sources()
    checker = _checker()
    ast_result = sources.derive_ast_sources(REPO_ROOT)
    token_result = checker.derive_token_sources(REPO_ROOT)
    reconciled = checker.reconcile_source_derivations(ast_result, token_result)

    for result in (ast_result, token_result):
        receipt = result.receipt
        admitted_paths = tuple(member.path for member in result.admitted_sources)
        candidate_paths = tuple(
            sorted(
                {row.path for row in result.rows}
                | {member.path for member in receipt.may_not_use_for_raw_members}
            )
        )
        role_counts = Counter(row.role for row in result.rows)

        assert admitted_paths == candidate_paths
        assert receipt.scanned_python_count == len(candidate_paths)
        assert receipt.raw_candidate_count == len(result.rows)
        assert receipt.role_counts == {
            role: role_counts[role] for role in sources.SourceInventoryRole
        }
        assert receipt.exact_field_file_count == sum(
            row.role
            not in {
                sources.SourceInventoryRole.SUBSTRING_COLLISION,
                sources.SourceInventoryRole.AMBIGUOUS,
            }
            for row in result.rows
        )
        assert receipt.declaring_file_count == sum(
            row.role
            in {
                sources.SourceInventoryRole.DECLARES_ONLY,
                sources.SourceInventoryRole.DECLARES_AND_CONSUMES,
            }
            for row in result.rows
        )
        assert receipt.consuming_file_count == sum(
            row.role
            in {
                sources.SourceInventoryRole.CONSUMES_ONLY,
                sources.SourceInventoryRole.DECLARES_AND_CONSUMES,
            }
            for row in result.rows
        )
    assert ast_result.admitted_sources == token_result.admitted_sources
    assert ast_result.receipt.role_counts == token_result.receipt.role_counts
    assert not reconciled.disagreements
    posture = next(row for row in reconciled.rows if row.path.endswith("claims/posture.py"))
    assert posture.role == "declares_and_consumes"
    assert posture.declaration_coordinates[0].line > 0
    collision = next(row for row in reconciled.rows if row.role == "substring_collision")
    assert collision.path.endswith("data_forge/domains/academic/batch/best_snapshot.py")
    assert collision.issue_codes == ("DS11-SOURCE-COLLISION",)
    witness = next(row for row in token_result.rows if row.role == "declares_only")
    mutated_rows = tuple(
        row.model_copy(update={"role": "carries_only"}) if row.path == witness.path else row
        for row in token_result.rows
    )
    disagreement = checker.reconcile_source_derivations(
        ast_result,
        token_result.model_copy(update={"rows": mutated_rows}),
    )
    ambiguous = next(row for row in disagreement.rows if row.path == witness.path)
    assert disagreement.disagreements == (witness.path,)
    assert ambiguous.role == "ambiguous"
    assert ambiguous.resolution == "ambiguous"
    assert ambiguous.issue_codes == ("DS11-SOURCE-DERIVATION-DISAGREEMENT",)
    assert (
        min(
            coordinate.line
            for coordinate in (
                *ambiguous.declaration_coordinates,
                *ambiguous.carrier_coordinates,
                *ambiguous.consumer_coordinates,
            )
        )
        > 0
    )


@pytest.mark.parametrize(
    ("source", "expected_role"),
    [
        pytest.param(
            "report = authoritative_for\nmetrics: dict[str, int | float] = report\n",
            "carries_only",
            id="annotation-operator-is-not-value-semantics",
        ),
        pytest.param(
            "report = authoritative_for\nmetrics: dict = report\n",
            "carries_only",
            id="bare-dict-annotation-control",
        ),
        pytest.param(
            "report = authoritative_for\nmetrics: dict = report | other\n",
            "consumes_only",
            id="value-set-union-remains-semantic",
        ),
        pytest.param(
            'report = {"authoritative_for": list(batch.authoritative_for)}\n'
            "metrics: dict[~authoritative_for] = report\n",
            "carries_only",
            id="annotation-unary-operator-is-not-value-semantics",
        ),
        pytest.param(
            'report = {"authoritative_for": list(batch.authoritative_for)}\n'
            "metrics: dict = not authoritative_for\n",
            "consumes_only",
            id="value-unary-operator-remains-semantic",
        ),
    ],
)
def test_tokenizer_matches_ast_when_annotations_and_value_operators_share_a_statement(
    tmp_path: Path,
    source: str,
    expected_role: str,
) -> None:
    """Catch `_token_use_is_semantic` treating annotation operators as value evidence."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    probe = repo / "src/polisyos/annotation_probe.py"
    probe.write_text(source, encoding="utf-8")

    ast_row = next(
        row
        for row in _sources().derive_ast_sources(repo).rows
        if row.path == "src/polisyos/annotation_probe.py"
    )
    token_row = next(
        row
        for row in _checker().derive_token_sources(repo).rows
        if row.path == "src/polisyos/annotation_probe.py"
    )

    assert ast_row.path == token_row.path == "src/polisyos/annotation_probe.py"
    assert ast_row.role == expected_role
    assert token_row.role == expected_role


def test_literal_censuses_reconcile_for_both_complete_walks() -> None:
    """Catch a compiler mutation that drops wrappers, empty sites, or denied purposes."""
    ast_result = _sources().derive_ast_sources(REPO_ROOT)
    token_result = _checker().derive_token_sources(REPO_ROOT)
    ast_receipt = ast_result.receipt
    token_receipt = token_result.receipt

    for result in (ast_result, token_result):
        receipt = result.receipt
        direct_sites = tuple(
            site
            for row in result.rows
            for site in row.authoritative_sites
            if site.declaration_form == "assignment"
            and site.wrapper_kind == "direct"
            and site.resolution == "resolved"
        )
        wrapper_sites = tuple(
            site
            for row in result.rows
            for site in row.authoritative_sites
            if site.declaration_form == "assignment"
            and site.wrapper_kind != "dynamic"
            and site.resolution == "resolved"
        )
        denied_sites = receipt.may_not_use_for_sites
        assert (
            receipt.direct_literal_site_count,
            receipt.direct_literal_file_count,
            receipt.direct_literal_subject_count,
            receipt.direct_empty_site_count,
        ) == (
            len(direct_sites),
            len({site.coordinate.path for site in direct_sites}),
            len({value for site in direct_sites for value in site.values}),
            sum(not site.values for site in direct_sites),
        )
        assert (
            receipt.wrapper_literal_site_count,
            receipt.wrapper_literal_file_count,
            receipt.wrapper_literal_subject_count,
        ) == (
            len(wrapper_sites),
            len({site.coordinate.path for site in wrapper_sites}),
            len({value for site in wrapper_sites for value in site.values}),
        )
        assert (
            receipt.may_not_use_for_raw_file_count,
            receipt.may_not_use_for_literal_site_count,
            receipt.may_not_use_for_literal_file_count,
            receipt.may_not_use_for_literal_subject_count,
        ) == (
            len(receipt.may_not_use_for_raw_members),
            len(denied_sites),
            len({site.coordinate.path for site in denied_sites}),
            len({value for site in denied_sites for value in site.values}),
        )
    reconciled = _checker().reconcile_source_derivations(ast_result, token_result)
    inventory_denied = tuple(
        site
        for row in reconciled.rows
        for site in row.forbidden_sites
        if site.declaration_form == "assignment"
        and site.wrapper_kind != "dynamic"
        and site.resolution == "resolved"
    )
    actual_composition = tuple(
        sorted(
            [
                ("inventory", site.coordinate.path, site.coordinate.symbol, site.values)
                for site in inventory_denied
            ]
            + [
                ("denied_only", site.coordinate.path, site.coordinate.symbol, site.values)
                for site in reconciled.may_not_use_for_denied_only_sites
            ]
        )
    )
    expected_composition = (
        (
            "denied_only",
            "src/polisyos/core/contracts/search.py",
            "SearchCandidate",
            (),
        ),
        (
            "denied_only",
            "src/polisyos/core/contracts/semantic_composition_binding.py",
            "RegisteredDerivedInputEvaluation",
            (
                "claim_evidence",
                "publication",
                "observed_measurement",
                "source_currentness",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/core/contracts/semantic_derived_binding.py",
            "DerivedInputEvaluation",
            (
                "claim_evidence",
                "publication",
                "observed_measurement",
                "source_currentness",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/data_forge/domains/catalog/knowledge/acquisition_authority.py",
            "AcquisitionAuthorityProvision",
            ("acquisition_registry_self_authorization",),
        ),
        (
            "denied_only",
            "src/polisyos/lex/legal_evaluation/edition_comparison.py",
            "_Record",
            (
                "verified_current_permission",
                "institutional_competence",
                "legal_equivalence",
                "outside_tested_denominator",
                "publication_authority",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/runtime/http/services/predictive_calibration.py",
            "PredictiveCalibrationAssociation",
            (
                "promotion",
                "publication",
                "policy_selection",
                "causal_effect_claim",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/runtime/quality/approval.py",
            "ProductionApprovalCurrentnessProjection",
            (
                "production_approval",
                "publication",
                "agent_effect",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/runtime/quality/correlated_policy_stress.py",
            "CorrelatedPolicyStressComparison",
            (
                "empirical_causal_effect",
                "validated_real_world_risk",
                "deployment_authority",
                "publication_authority",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/runtime/quality/design_search_portfolio.py",
            "DesignSearchRead",
            (
                "population_effect_authority",
                "legal_compliance",
                "authorized_social_ranking",
                "publication_authority",
                "unbounded_optimality",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/runtime/quality/local_data_only_test.py",
            "LocalDataOnlyTestEligibility",
            (
                "production_promotion",
                "real_public_release",
                "causal_effect",
            ),
        ),
        (
            "denied_only",
            "src/polisyos/runtime/quality/proving_ground/pinned_route_demand_home.py",
            "Layer3GXPinnedRequest",
            (),
        ),
        (
            "inventory",
            "src/polisyos/core/contracts/runtime.py",
            "UniversalAuthorityProfile",
            (),
        ),
        (
            "inventory",
            "src/polisyos/core/contracts/semantic_input_binding.py",
            "RetainedFabricInputScopeProjection",
            (
                "evidence_admission",
                "source_currentness",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/core/derivations.py",
            "CompositionCertificate",
            (
                "acquisition_passport",
                "observed_series",
                "source_observation",
            ),
        ),
        (
            "inventory",
            "src/polisyos/data_forge/_ukraine_release_contracts.py",
            "D5ReleaseHandoffRequest",
            (
                "legal_intervention_compilation",
                "governance_admissibility",
                "release_acceptance",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/data_forge/domains/legal/source_relation.py",
            "LegalSourceRelationReceipt",
            (
                "complete_legal_claim",
                "legal_effect",
                "institutional_authority",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/data_forge/read_api/ukraine.py",
            "VerifiedUkraineReleaseArtifacts",
            (
                "governance_admissibility",
                "release_acceptance",
                "publication",
                "method_validity",
            ),
        ),
        (
            "inventory",
            "src/polisyos/data_forge/read_api/ukraine.py",
            "VerifiedUkraineStageArtifacts",
            (
                "governance_admissibility",
                "release_acceptance",
                "legal_intervention_compilation",
                "method_validity",
            ),
        ),
        (
            "inventory",
            "src/polisyos/evidence/portfolio/conflict_records.py",
            "ConflictAuthorityEnvelope",
            (
                "claim_authority",
                "support_strength",
                "legal_authority",
                "method_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/fabric/connectors/federation/holder_execution.py",
            "HolderJurisdictionComparison",
            (
                "individual_outcomes",
                "causal_effects",
                "public_release",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/data_plane/bindings.py",
            "_UkraineMethodInputBundle",
            (
                "governance_admissibility",
                "method_validity",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/validation/release_acceptance.py",
            "FoundryReleaseAcceptanceReceipt",
            (
                "release_admissibility",
                "governance_admissibility",
                "publication_authorization",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/welfare/frontier_emitter.py",
            "ParetoFrontierRecord",
            (
                "value_choice_authority",
                "scalar_welfare_authority",
                "claim_authority",
                "projection_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/welfare/frontier_emitter.py",
            "ValueChoiceDecisionPoint",
            (
                "pareto_frontier_fact",
                "scalar_welfare_authority",
                "claim_authority",
                "projection_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/welfare/frontier_emitter.py",
            "WelfareAuditTrail",
            (
                "scalar_welfare_authority",
                "claim_authority",
                "projection_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/welfare/frontier_emitter.py",
            "WelfareFrontierSurface",
            (
                "scalar_welfare_authority",
                "claim_authority",
                "runtime_closeout_authority",
                "approval_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/foundry/welfare/social_weight_provenance.py",
            "SocialWeightProvenance",
            (
                "claim_authority",
                "pareto_frontier_fact",
                "scalar_welfare_authority",
                "projection_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/ir/analytics/literature.py",
            "AdmittedClaimAdjudicationBatch",
            (
                "method_validity",
                "governance_admissibility",
            ),
        ),
        (
            "inventory",
            "src/polisyos/lex/knowledge/multilingual_assurance.py",
            "SourceRenditionAssurance",
            (
                "legal_authority",
                "semantic_equivalence",
                "outside_tested_denominator",
                "operator_comprehension",
                "rtl_accessibility",
            ),
        ),
        (
            "inventory",
            "src/polisyos/lex/normpack/corpus_review.py",
            "LegalCorpusRead",
            (
                "current_law_outside_selected_cutoff",
                "legal_effect",
                "institutional_authority",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/obligation_rules/catalog.py",
            "ObligationRule",
            (
                "claim_evidence_authority",
                "silent_rulebook_admission",
                "llm_candidate_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/participation_requirement/__init__.py",
            "ParticipationAuthorityBoundary",
            (
                "participation_evidence_authority",
                "participation_authority",
                "claim_support_authority",
                "closeout_authority",
                "projection_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/http/services/acquisition_action_service.py",
            "CandidateExperimentN5ResultProjection",
            (
                "n5_evaluation_retention",
                "claim_authority",
                "publication_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/http/services/human_decision_contracts.py",
            "HumanDecisionReviewEffectivenessResponse",
            (
                "current_run_closeout_block",
                "publication_block",
                "claim_support_downgrade",
                "authorization_writer_provenance",
                "forensic_tamper_detection",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/capability_authority.py",
            "CapabilityBindingResult",
            (
                "projection_authority",
                "scorecard_authority_without_binding_status",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/capability_index.py",
            "AuthorityEnvelope",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/capability_index.py",
            "CapabilityIndexDiscoveryRow",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/capability_index.py",
            "EvidenceCapability",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/concept_spine.py",
            "build_concept_spine_bridge_authority_record",
            (
                "producer_domain_truth",
                "public_projection_authority",
                "evidence_strength",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/conditional_model_decision.py",
            "ConditionalModelDecision",
            (
                "deployment",
                "publication",
                "claim_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/confirmatory_feedback.py",
            "_StoredFeedback",
            (
                "operative_posterior",
                "effect_validation",
                "world_write",
                "institutional_authority",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/construct_registry.py",
            "ConstructAliasDeprecation",
            (
                "evidence_authority_selector",
                "production_closeout_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/design_axes/value_choice_provenance.py",
            "NormativeAuthorizationRecord",
            (
                "legal_competence",
                "democratic_legitimacy",
                "claim_evidence",
                "policy_optimality",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/design_axes/value_choice_provenance.py",
            "NormativeGenerationDisposition",
            (
                "compiled_run_membership",
                "pareto_dominance",
                "empirical_value_authority",
                "legal_competence",
                "democratic_legitimacy",
                "claim_evidence",
                "publication_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/design_axes/value_comparison.py",
            "ValueComparison",
            (
                "legal_competence",
                "democratic_legitimacy",
                "claim_evidence",
                "empirical_effect_authority",
                "policy_optimality",
                "publication_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/design_feedback.py",
            "_Decision",
            (
                "external_acquisition",
                "publication",
                "deployment",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/generation_cycle.py",
            "_s10_value_authority_boundary",
            (
                "production_recommendation",
                "production_claim_authority",
                "rollout_authority",
                "publication_authority",
                "claim_authority",
                "closeout_authority",
                "approval_authority",
                "scorecard_authority",
                "preference_learning_authority",
                "s11_calibration",
                "s12_envelope_growth",
                "s13_accountability_closure",
                "s14_universality",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/institutional_event_intake.py",
            "_IntakeProjection",
            (
                "exercising_external_authority",
                "causal_effect_identification",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/joint_simulation_horizon.py",
            "SimulationProofReceipt",
            (
                "world_credal_state_shrinkage",
                "promotion",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/legal_action_applicability.py",
            "_StoredAssessment",
            (
                "external_legal_determination",
                "unscoped_current_law",
                "causal_population_membership",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/legal_amendment_search.py",
            "_SearchRecord",
            (
                "enactment",
                "current_legal_permission",
                "institutional_action",
                "publication_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/causal_forecast_search.py",
            "Layer3G2MethodValidityTransportRecord",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/governed_promotion_gate.py",
            "Layer3G4GroundedContractRef",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/governed_promotion_gate.py",
            "_fixture_g4_grounded_g1_row",
            (
                "claim_authority",
                "production_authority",
                "layer3_g4_governed_promotion_state",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/proving_ground_conversion.py",
            "Layer3G5ConversionEligibilityLedger",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/proving_ground_conversion.py",
            "Layer3G5DemandPullAttemptRecord",
            (
                "conversion_authority",
                "production_authority",
                "closeout_authority",
                "useful_design_credit",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/proving_ground_conversion.py",
            "Layer3G5G4HandoffResolution",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/proving_ground_conversion.py",
            "Layer3G5G4PromotionRecordResolution",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/proving_ground_conversion.py",
            "Layer3G5GroundedEvidenceRef",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/proving_ground_conversion.py",
            "Layer3G5W12DConsumerGate",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/region_widening.py",
            "Layer3G7RegionCaseConversionInput",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/proving_ground/region_widening.py",
            "Layer3G7S12GrowthThermometerProjection",
            (),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/study_protocol.py",
            "StudyProtocolRead",
            (
                "field_conduct",
                "institutional_authority",
                "operative_posterior",
                "publication",
            ),
        ),
        (
            "inventory",
            "src/polisyos/runtime/quality/workspace/foundry_consumption.py",
            "consume_from_state",
            (
                "design_decision_authority",
                "production_recommendation",
                "publication_authority",
                "causal_identification",
                "execution_cost_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/scientist/governance/blueprint_release.py",
            "ReleaseDecisionPacket",
            (
                "publication_authorization",
                "legal_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/scientist/governance/blueprint_release.py",
            "_ScientistReleasePostflightReceipt",
            (
                "legal_authority",
                "publication_authorization",
            ),
        ),
        (
            "inventory",
            "src/polisyos/scientist/governance/blueprint_release.py",
            "_ScientistReleasePredicateReceipt",
            (
                "release_admissibility",
                "publication_authorization",
                "legal_authority",
            ),
        ),
        (
            "inventory",
            "src/polisyos/scientist/governance/continuous/reissue.py",
            "PartialPublicationState",
            (
                "claim_evidence_authority",
                "mandatory_public_revalidation_policy",
                "scorecard_authority",
                "silent_current_logic_upgrade",
            ),
        ),
    )
    assert actual_composition == tuple(sorted(expected_composition))
    assert (
        (
            *inventory_denied,
            *reconciled.may_not_use_for_denied_only_sites,
        )
        == ast_receipt.may_not_use_for_sites
        == token_receipt.may_not_use_for_sites
    )


def test_unrelated_source_change_does_not_stale_posture_receipt(tmp_path: Path) -> None:
    """Bind receipts to authority/denial candidates, not every Python source byte."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    unrelated = repo / "src/polisyos/unrelated.py"
    unrelated.write_text('"""Unmarked source."""\nVALUE = 1\n', encoding="utf-8")
    before = (
        _sources().derive_ast_sources(repo),
        _checker().derive_token_sources(repo),
    )

    unrelated.write_text('"""Changed unmarked source."""\nVALUE = 2\n', encoding="utf-8")
    after = (
        _sources().derive_ast_sources(repo),
        _checker().derive_token_sources(repo),
    )

    assert after == before


def test_all_declaration_forms_survive_and_ambiguity_never_invents_subject(
    tmp_path: Path,
) -> None:
    """Catch parameter promotion, declaration-site loss, or guessed ambiguity subjects."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    probe = repo / "src/polisyos/declaration_forms.py"
    probe.write_text(
        "def carrier(authoritative_for=('parameter_default',)):\n"
        "    return authoritative_for\n\n"
        "class Producer:\n"
        "    pass\n\n"
        "keyword = Producer(authoritative_for=('keyword_claim',))\n"
        "mapping = {'authoritative_for': ('dict_claim',)}\n"
        "dynamic_value = tuple(value for value in ('dynamic_claim',))\n"
        "dynamic = Producer(authoritative_for=dynamic_value)\n",
        encoding="utf-8",
    )
    sources = _sources()
    checker = _checker()
    ast_result = sources.derive_ast_sources(repo)
    token_result = checker.derive_token_sources(repo)
    reconciled = checker.reconcile_source_derivations(ast_result, token_result)
    assert not reconciled.disagreements
    row = next(item for item in reconciled.rows if item.path.endswith("declaration_forms.py"))
    assert any(
        coordinate.line == 1 and coordinate.use_kind == "carrier"
        for coordinate in row.carrier_coordinates
    )
    sites = {
        (site.declaration_form, site.coordinate.line): (site.values, site.resolution)
        for site in row.authoritative_sites
    }
    assert sites[("keyword", 7)] == (("keyword_claim",), "resolved")
    assert sites[("dict_key", 8)] == (("dict_claim",), "resolved")
    assert sites[("keyword", 10)] == ((), "runtime_bound")
    assert all(site.coordinate.line != 1 for site in row.authoritative_sites)

    token_row = next(item for item in token_result.rows if item.path == row.path)
    target = next(site for site in token_row.authoritative_sites if site.coordinate.line == 7)
    changed_site = target.model_copy(update={"values": ("different_claim",)})
    changed_row = token_row.model_copy(
        update={
            "authoritative_sites": tuple(
                changed_site if site == target else site for site in token_row.authoritative_sites
            )
        }
    )
    changed_token = token_result.model_copy(
        update={
            "rows": tuple(
                changed_row if item.path == row.path else item for item in token_result.rows
            )
        }
    )
    ambiguous = checker.reconcile_source_derivations(ast_result, changed_token)
    ambiguous_row = next(item for item in ambiguous.rows if item.path == row.path)
    assert ambiguous_row.role == "ambiguous"
    bindings = sources.compile_source_claim_bindings(ambiguous, package_owners={})
    affected = [item for item in bindings if item.coordinate.path == row.path]
    assert affected
    assert all(item.subject is None for item in affected)
    assert all(item.resolution == "ambiguous" for item in affected)


def test_new_authority_producer_grows_register_without_register_edit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Grow through the canonical writer while every governed source stays unchanged."""
    scratch = tmp_path / "repo"
    _copy_compiler_inputs(scratch, full_source=True)
    sources = _sources()
    checker = _checker()
    baseline_register, baseline_bytes = checker.compile_claim_posture_register(
        scratch, register_as_of=FROZEN_AS_OF
    )
    before_ast = sources.derive_ast_sources(scratch)
    before_token = checker.derive_token_sources(scratch)
    dashboard_sources = tuple(
        sorted(
            path
            for path in (REPO_ROOT / "apps/runtime-dashboard/src").rglob("*")
            if path.is_file()
            and path.suffix in {".ts", ".tsx"}
            and not path.name.endswith(".d.ts")
            and ".stories." not in path.name
            and not any(marker in path.name for marker in (".test.", ".spec.", ".a11y.test."))
            and not ("src/test" in path.as_posix() and path.suffix == ".tsx")
        )
    )
    assert dashboard_sources
    governed_before = {
        path.relative_to(REPO_ROOT).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in dashboard_sources
    }
    governed_before.update(
        {
            path: sha256((REPO_ROOT / path).read_bytes()).hexdigest()
            for path in (
                "architecture/imports/policy.toml",
                "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json",
                "apps/runtime-dashboard/src/app/routes/routes.tsx",
                "apps/runtime-dashboard/src/shared/i18n/locales/en.json",
                "apps/runtime-dashboard/src/shared/i18n/locales/uk.json",
            )
        }
    )
    probe = scratch / "src/polisyos/scientist/evidence/claims/ds11_growth_probe.py"
    probe.write_text(
        '"""Scratch-only free-growth producer."""\n\n'
        "class DS11GrowthProbe:\n"
        '    authoritative_for = ("ds11_free_growth_probe",)\n'
        '    may_not_use_for = ("publication_authority",)\n',
        encoding="utf-8",
    )
    after_ast = sources.derive_ast_sources(scratch)
    after_token = checker.derive_token_sources(scratch)
    reconciled = checker.reconcile_source_derivations(after_ast, after_token)
    bindings = sources.compile_source_claim_bindings(reconciled, package_owners={})

    for before, after in (
        (before_ast.receipt, after_ast.receipt),
        (before_token.receipt, after_token.receipt),
    ):
        assert after.scanned_python_count == before.scanned_python_count + 1
        assert after.raw_candidate_count == before.raw_candidate_count + 1
        assert after.exact_field_file_count == before.exact_field_file_count + 1
        assert after.declaring_file_count == before.declaring_file_count + 1
        assert after.direct_literal_site_count == before.direct_literal_site_count + 1
        assert after.direct_literal_subject_count == before.direct_literal_subject_count + 1
    assert not reconciled.disagreements
    growth = [binding for binding in bindings if binding.subject == "ds11_free_growth_probe"]
    assert len(growth) == 1
    assert growth[0].coordinate.path.endswith("ds11_growth_probe.py")
    assert growth[0].coordinate.symbol == "DS11GrowthProbe"
    assert growth[0].may_not_use_for == ("publication_authority",)
    assert growth[0].content_digest == "sha256:" + sha256(probe.read_bytes()).hexdigest()
    assert growth[0].source_state == "not_established"

    blocked_register, _ = checker.compile_claim_posture_register(
        scratch, register_as_of=FROZEN_AS_OF
    )
    blocked_row = next(
        row for row in blocked_register.claims if row.subject == "ds11_free_growth_probe"
    )
    assert blocked_row.effective_state == "blocked"

    probe.write_text(
        probe.read_text(encoding="utf-8")
        + "    trust_claim_posture = {\n"
        + '        "schema_version": "policyos.trust.producer_posture.v1",\n'
        + '        "subject": "ds11_free_growth_probe",\n'
        + '        "source_state": "planned",\n'
        + '        "owner": "team-scientist",\n'
        + '        "closure_signal": "uv run pytest tests/example/test_growth.py -q",\n'
        + "    }\n",
        encoding="utf-8",
    )
    planned_register, planned_bytes = checker.compile_claim_posture_register(
        scratch, register_as_of=FROZEN_AS_OF
    )
    planned_row = next(
        row for row in planned_register.claims if row.subject == "ds11_free_growth_probe"
    )
    assert planned_row.effective_state == "planned"
    assert len(planned_register.admitted_sources) == len(baseline_register.admitted_sources) + 1
    assert len(planned_register.claims) == len(baseline_register.claims) + 1
    assert planned_row.source_bindings[0].owner.owner == "team-scientist"

    output_root = tmp_path / "output"
    assert (
        checker.main(
            [
                "--repo-root",
                str(scratch),
                "--output-root",
                str(output_root),
                "--write",
                "--json",
            ]
        )
        == 0
    )
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["declared_outputs"] == [
        "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    ]
    assert cli_report["write_set"] == [
        "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    ]
    written = output_root / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    assert written.read_bytes() == planned_bytes
    assert {
        path.relative_to(output_root).as_posix()
        for path in output_root.rglob("*")
        if path.is_file()
    } == {"apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"}
    assert (
        REPO_ROOT / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    ).read_bytes() != planned_bytes
    assert baseline_bytes != planned_bytes
    governed_after = {
        path.relative_to(REPO_ROOT).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in dashboard_sources
    }
    governed_after.update(
        {
            path: sha256((REPO_ROOT / path).read_bytes()).hexdigest()
            for path in (
                "architecture/imports/policy.toml",
                "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json",
                "apps/runtime-dashboard/src/app/routes/routes.tsx",
                "apps/runtime-dashboard/src/shared/i18n/locales/en.json",
                "apps/runtime-dashboard/src/shared/i18n/locales/uk.json",
            )
        }
    )
    assert governed_after == governed_before


def test_producer_posture_metadata_is_strict_and_cannot_fabricate_support(
    tmp_path: Path,
    capsys,
) -> None:
    """Accept only the closed candidate/planned grammar from both derivations."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    probe = repo / "src/polisyos/example.py"
    original = probe.read_text(encoding="utf-8")
    metadata = (
        '\n    trust_claim_posture = {"schema_version": '
        '"policyos.trust.producer_posture.v1", "subject": "example_claim", '
        '"source_state": "planned", "owner": "team-example", '
        '"closure_signal": "uv run pytest tests/example.py -q"}\n'
    )
    probe.write_text(original + metadata, encoding="utf-8")
    checker = _checker()
    register, _ = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    assert (
        next(row for row in register.claims if row.subject == "example_claim").effective_state
        == "planned"
    )
    cli_exit = checker.main(["--repo-root", str(repo), "--check-sources", "--json"])
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_exit == 0
    assert cli_report["verdict"] == "PASS"

    for forbidden in (
        '"effective_state": "supported"',
        '"establishment_class": "recomputed"',
        '"jurisdiction": "global"',
        '"review_on": "2026-08-26"',
        '"evidence_refs": []',
    ):
        probe.write_text(
            original + metadata.replace('"closure_signal":', f'{forbidden}, "closure_signal":'),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="DS11-PRODUCER-METADATA"):
            checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)


def test_producer_posture_metadata_ast_tokenizer_disagreement_is_blocked(
    tmp_path: Path,
) -> None:
    """A metadata mismatch cannot be silently selected from either derivation."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    probe = repo / "src/polisyos/example.py"
    probe.write_text(
        probe.read_text(encoding="utf-8")
        + '\n    trust_claim_posture = {"schema_version": '
        + '"policyos.trust.producer_posture.v1", "subject": "example_claim", '
        + '"source_state": "planned", "owner": "team-example", '
        + '"closure_signal": "uv run pytest tests/example.py -q"}\n',
        encoding="utf-8",
    )
    sources = _sources()
    checker = _checker()
    ast_result = sources.derive_ast_sources(repo)
    token_result = checker.derive_token_sources(repo)
    token_row = token_result.rows[0]
    assert len(token_row.producer_metadata) == 1
    changed = token_row.model_copy(
        update={
            "producer_metadata": (
                token_row.producer_metadata[0].model_copy(update={"owner": "team-forged"}),
            )
        }
    )
    changed_token = token_result.model_copy(update={"rows": (changed,)})
    reconciled = checker.reconcile_source_derivations(ast_result, changed_token)
    assert reconciled.disagreements
    assert reconciled.rows[0].resolution == "ambiguous"
    assert reconciled.rows[0].producer_metadata == ()


def test_c05_rejects_unsafe_tmpdir_before_temporary_directory_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checker rejects checkout and symlink-parent temp bases before allocation."""
    checker = _checker()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    protected = checkout / "source.txt"
    protected.write_text("source preimage\n", encoding="utf-8")
    physical_parent = tmp_path / "physical-parent"
    physical_parent.mkdir()
    physical_temp = physical_parent / "temp"
    physical_temp.mkdir()
    symlink_parent = tmp_path / "symlink-parent"
    symlink_parent.symlink_to(physical_parent, target_is_directory=True)
    allocations: list[Path] = []

    def record_allocation(*, prefix: str, dir: Path) -> object:
        allocations.append(dir)
        raise AssertionError("TemporaryDirectory must not run for an unsafe base")

    monkeypatch.setattr(checker.tempfile, "TemporaryDirectory", record_allocation)
    cases = (
        (checkout, "outside and not an ancestor"),
        (symlink_parent / "temp", "without symlink components"),
    )
    for selected_base, expected_detail in cases:
        monkeypatch.setenv("TMPDIR", str(selected_base))
        with pytest.raises(checker._PostureInspectionError) as failure:
            checker.run_corruption_probes(repo_root=checkout, register_as_of=FROZEN_AS_OF)

        assert failure.value.stage == "corruption_probe_write_confinement"
        assert expected_detail in str(failure.value)
        assert allocations == []
        assert sorted(path.name for path in checkout.iterdir()) == ["source.txt"]
        assert protected.read_text(encoding="utf-8") == "source preimage\n"
        assert sorted(path.name for path in physical_parent.iterdir()) == ["temp"]


def test_c05_corruption_matrix_is_complete_semantic_and_scratch_bounded(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise all C05 mutations in the confined worker and inspect its receipt."""
    checker = _checker()
    exit_code = checker.main(
        ["--repo-root", str(REPO_ROOT), "--check", "--corruption-probes", "--json"]
    )
    report = json.loads(capsys.readouterr().out)
    if report.get("verdict") == "UNRUN":
        assert exit_code == 2
        assert report["failure_stage"] in {
            "corruption_probe_write_confinement",
            "corruption_probe_write_confinement_timeout",
        }
        assert report["unrun_code"] == "DS11-INSPECTION-INCOMPLETE"
        if report["failure_stage"] == "corruption_probe_write_confinement_timeout":
            assert "worker exceeded 600 seconds" in report["error"]
        else:
            assert "filesystem write boundary unavailable" in report["error"]
        pytest.skip(f"native filesystem write fence UNRUN: {report['error']}")

    assert exit_code == 0
    matrix = report["corruption_probes"]
    assert matrix["probe_count"] == 15
    assert matrix["rejected_count"] == 15
    assert matrix["scratch_escape_count"] == 0
    assert matrix["scratch_escape_paths"] == []
    assert matrix["snapshot_scope"] == "trust_family_isolated_source_copy"
    assert matrix["source_basis_family_id"] == "trust-claim-posture-register"
    assert matrix["write_boundary"]["scope"] == "entire_probe_worker_process_tree"
    assert matrix["write_boundary"]["writable_root"] == "fresh_external_temporary_directory_only"
    assert [probe["probe_id"] for probe in matrix["results"]] == sorted(
        probe["probe_id"] for probe in matrix["results"]
    )
    assert {probe["probe_id"] for probe in matrix["results"]} == {
        "anti_role_removal",
        "body_fact_removal",
        "candidate_to_supported",
        "crm_omission",
        "dynamic_source_silently_dropped",
        "forbidden_purpose_removal",
        "limitation_omission",
        "machine_reserialization",
        "manages_your_cases",
        "performance_relabel",
        "planned_to_supported",
        "review_refresh_without_evidence",
        "row_reorder",
        "scope_assumption_change",
        "source_digest_rebinding",
    }
    expected_reasons = {
        "anti_role_removal": ["DS11-IDENTITY-ANTI-ROLE-DRIFT"],
        "body_fact_removal": ["DS11-A11Y-CERTIFICATION-NOT-EARNED"],
        "candidate_to_supported": ["DS11-STATUS-UPGRADE"],
        "crm_omission": ["DS11-IDENTITY-ANTI-ROLE-DRIFT"],
        "dynamic_source_silently_dropped": ["DS11-SOURCE-DERIVATION-DISAGREEMENT"],
        "forbidden_purpose_removal": ["DS11-AUTHORITY-PURPOSE-DENIED"],
        "limitation_omission": ["DS11-DOM-PARITY-DRIFT"],
        "machine_reserialization": ["DS11-MACHINE-BYTE-DRIFT"],
        "manages_your_cases": ["DS11-IDENTITY-COPY-UNBOUND"],
        "performance_relabel": ["DS11-PERFORMANCE-NOT-EARNED"],
        "planned_to_supported": ["DS11-STATUS-UPGRADE"],
        "review_refresh_without_evidence": ["DS11-REVIEW-MISSING-OR-STALE"],
        "row_reorder": ["DS11-DOM-PARITY-DRIFT"],
        "scope_assumption_change": ["DS11-GATE-PREDICATE-NOT-ESTABLISHED"],
        "source_digest_rebinding": ["DS11-SOURCE-CONTENT-NOT-BOUND"],
    }
    assert {
        probe["probe_id"]: probe["reason_codes"] for probe in matrix["results"]
    } == expected_reasons
    assert all(probe["outcome"] == "rejected" for probe in matrix["results"])
    assert all(
        probe["reason_codes"] == sorted(probe["reason_codes"]) for probe in matrix["results"]
    )
    assert all(probe["reason_codes"] for probe in matrix["results"])
    assert all(
        probe["declared_outputs"] == [] and probe["write_set"] == [] for probe in matrix["results"]
    )
    assert report["declared_outputs"] == []
    assert report["write_set"] == []


def test_identity_parser_derives_seven_anti_roles_including_crm() -> None:
    """Catch a parser mutation that samples or hand-enumerates the anti-role paragraph."""
    boundary = _checker().derive_identity_boundary(REPO_ROOT)
    assert tuple(item.display_label for item in boundary.anti_roles) == (
        "administrator",
        "executor",
        "case-management system",
        "court",
        "notification channel",
        "payment system",
        "CRM",
    )
    document_lines = (REPO_ROOT / IDENTITY_PATH).read_text(encoding="utf-8").splitlines()
    paragraph_with_marker = "\n".join(
        document_lines[boundary.paragraph_start_line - 1 : boundary.paragraph_end_line]
    )
    marker = "**Anti-roles (binding):** "
    assert paragraph_with_marker.startswith(marker)
    paragraph = paragraph_with_marker.removeprefix(marker)
    assert paragraph.startswith("PolicyOS is not an administrator")
    assert paragraph.endswith("institutions.")
    assert boundary.paragraph_digest == "sha256:" + sha256(paragraph.encode("utf-8")).hexdigest()
    assert {item.line for item in boundary.anti_roles} == {boundary.paragraph_start_line}
    assert boundary.identity_statement == (
        "PolicyOS is the epistemic custodian of policy justification across the whole life of a\n"
        "policy: it owns everything it signs, for exactly as long as the signature publicly "
        "stands;\n"
        "it consumes everything others sign as typed evidence; and it makes no claims it cannot\n"
        "custody."
    )


def test_strict_artifact_rejects_rebound_identity_anti_role_removal(tmp_path: Path) -> None:
    """Bind emitted anti-roles to the ratified basis, not self-consistent receipts."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    checker = _checker()
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    register, _ = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    authored = register.model_dump(mode="json")
    anti_roles = authored["identity_boundary"]["anti_roles"]
    authored["identity_boundary"]["anti_roles"] = [
        item for item in anti_roles if item["display_label"] != "CRM"
    ]
    labels = tuple(item["display_label"] for item in authored["identity_boundary"]["anti_roles"])
    rebound_receipt = (
        "sha256:" + sha256(json.dumps(labels, separators=(",", ":")).encode("utf-8")).hexdigest()
    )
    authored["identity_boundary"]["derivation_receipt_digests"] = [
        rebound_receipt,
        rebound_receipt,
    ]
    rebound_identity = posture.IdentityBoundaryBinding.model_validate(authored["identity_boundary"])
    rebound_verifiers = posture.derive_admitted_verifiers(
        identity_boundary=rebound_identity,
        accessibility_document=register.accessibility_document,
        page_a11y_receipt=register.page_a11y_receipt,
    )
    authored["admitted_verifiers"] = [item.model_dump(mode="json") for item in rebound_verifiers]
    identity_verifier = next(
        item
        for item in authored["admitted_verifiers"]
        if item["verifier_kind"] == "identity_boundary_derivation"
    )
    for claim in authored["claims"]:
        for binding in claim["source_bindings"]:
            for evidence in binding["evidence_bindings"]:
                if evidence["verifier_ref"] == identity_verifier["ref"]:
                    evidence["verifier_provenance_ref"] = identity_verifier["provenance_ref"]

    with pytest.raises(ValueError, match=r"ratified identity|anti-role"):
        posture.validate_posture_register(_rebind_payload_digest(authored))


def test_compiler_emits_fixed_semantic_rows_and_complete_projection_membership(
    tmp_path: Path,
) -> None:
    """Catch empty semantic groups or omission of a required blocked posture family."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    register, _ = _checker().compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    assert register.rule_version == "policyos.trust.claim_posture_rules.v4"
    rows = {row.subject: row for row in register.claims}

    required = {
        "system_identity",
        "universal_custody_commitment",
        "historical_internal_accessibility_pre_audit",
        "current_accessibility_conformance",
        "external_accessibility_certification",
        "grounded_performance",
    }
    assert required <= set(rows)
    assert rows["system_identity"].effective_state == "supported"
    assert rows["universal_custody_commitment"].effective_state == "blocked"
    custody_source_refs = {
        source.debt_id: f"{source.path}#{source.debt_id}@{source.content_digest}"
        for source in register.custody_appointment_sources
    }
    assert {
        (
            binding.owner.owner,
            binding.owner.source_ref,
            binding.prerequisite_refs,
            binding.closure_signal,
        )
        for binding in rows["universal_custody_commitment"].source_bindings
    } == {
        (
            "team-runtime",
            custody_source_refs["DS11-PUBLISHED-SIGNATURE-WATCHER"],
            ("DS11-PUBLISHED-SIGNATURE-WATCHER",),
            "uv run pytest tests/integration/runtime_quality/"
            "test_published_signature_custody.py::"
            "test_every_public_signature_is_watched_for_staleness -q",
        ),
        (
            "team-scientist",
            custody_source_refs["DS11-CLAIM-LIFECYCLE-ORCHESTRATION"],
            ("DS11-CLAIM-LIFECYCLE-ORCHESTRATION",),
            "uv run pytest tests/integration/scientist/governance/"
            "test_claim_lifecycle_orchestration.py::"
            "test_monitor_event_persists_claim_supersession_without_in_place_edit -q",
        ),
        (
            "team-design",
            custody_source_refs["DS11-PUBLIC-SIGNATURE-POPULATION"],
            ("DS11-PUBLIC-SIGNATURE-POPULATION",),
            "uv run pytest tests/unit/runtime/http/test_public_export.py::"
            "test_first_governed_public_signature_is_custody_bound -q",
        ),
    }
    assert rows["historical_internal_accessibility_pre_audit"].effective_state == "blocked"
    assert rows["current_accessibility_conformance"].effective_state == "blocked"
    assert rows["external_accessibility_certification"].effective_state == "blocked"
    assert rows["grounded_performance"].effective_state == "blocked"

    groups = {group.group_id: group.claim_ids for group in register.projection_groups}
    assert all(groups.values())
    memberships = {claim_id for claim_ids in groups.values() for claim_id in claim_ids}
    claim_ids = {row.claim_id for row in register.claims}
    assert memberships == claim_ids
    assert all(
        len(claim_ids_) == len(set(claim_ids_)) and set(claim_ids_) <= claim_ids
        for claim_ids_ in groups.values()
    )

    identity = rows["system_identity"].source_bindings[0]
    evidence = identity.evidence_bindings[0]
    admitted = {member.path: member.content_digest for member in register.admitted_sources}
    assert DEBT_REGISTER_PATH not in admitted
    verifiers = {verifier.ref: verifier for verifier in register.admitted_verifiers}
    verifier = verifiers[evidence.verifier_ref]
    assert admitted[evidence.ref] == evidence.content_digest == identity.content_digest
    assert verifier.content_ref == evidence.ref
    assert verifier.content_digest == evidence.content_digest
    assert verifier.provenance_ref == evidence.verifier_provenance_ref

    orphaned = register.model_dump(mode="json")
    identity_claim_id = rows["system_identity"].claim_id
    for group in orphaned["projection_groups"]:
        group["claim_ids"] = [
            claim_id for claim_id in group["claim_ids"] if claim_id != identity_claim_id
        ]
    with pytest.raises(ValueError, match="projection_groups"):
        _owner("polisyos.scientist.evidence.claims.posture").validate_posture_register(orphaned)

    incomplete_custody = register.model_dump(mode="json")
    custody = next(
        item
        for item in incomplete_custody["claims"]
        if item["subject"] == "universal_custody_commitment"
    )
    scientist_arm = next(
        item for item in custody["source_bindings"] if item["owner"]["owner"] == "team-scientist"
    )
    scientist_arm["closure_signal"] = None
    with pytest.raises(ValueError, match=r"planned|closure"):
        _owner("polisyos.scientist.evidence.claims.posture").validate_posture_register(
            _rebind_payload_digest(incomplete_custody)
        )

    fabricated_custody = register.model_dump(mode="json")
    custody = next(
        item
        for item in fabricated_custody["claims"]
        if item["subject"] == "universal_custody_commitment"
    )
    fabricated_arm = next(
        item for item in custody["source_bindings"] if item["owner"]["owner"] == "team-runtime"
    )
    fabricated_arm["owner"]["owner"] = "team-fabricated"
    fabricated_arm["closure_signal"] = "python -c fabricated_owner_and_closure"
    with pytest.raises(ValueError, match=r"appointment|custody"):
        _owner("polisyos.scientist.evidence.claims.posture").validate_posture_register(
            _rebind_payload_digest(fabricated_custody)
        )

    rebound_row_ref = register.model_dump(mode="json")
    custody = next(
        item
        for item in rebound_row_ref["claims"]
        if item["subject"] == "universal_custody_commitment"
    )
    custody["source_bindings"][0]["owner"]["source_ref"] = (
        f"{DEBT_REGISTER_PATH}#DS11-CLAIM-LIFECYCLE-ORCHESTRATION@sha256:" + "0" * 64
    )
    with pytest.raises(ValueError, match=r"appointment|custody"):
        _owner("polisyos.scientist.evidence.claims.posture").validate_posture_register(
            _rebind_payload_digest(rebound_row_ref)
        )

    invented = register.model_dump(mode="json")
    custody = next(
        item for item in invented["claims"] if item["subject"] == "universal_custody_commitment"
    )
    fabricated = json.loads(json.dumps(custody))
    fabricated_subject = "fabricated_posture_claim"
    fabricated_claim_id = "claim-posture:" + sha256(fabricated_subject.encode("utf-8")).hexdigest()
    fabricated["claim_id"] = fabricated_claim_id
    fabricated["subject"] = fabricated_subject
    fabricated["family"] = "methodology"
    fabricated["authoritative_for"] = [fabricated_subject]
    for binding in fabricated["source_bindings"]:
        binding["subject"] = fabricated_subject
        binding["family"] = "methodology"
        binding["authoritative_for"] = [fabricated_subject]
        binding["authority_purpose"] = fabricated_subject
    invented["claims"].append(fabricated)
    invented["claims"].sort(key=lambda item: item["claim_id"])
    for group in invented["projection_groups"]:
        if group["group_id"] in {"methodology", "limitations"}:
            group["claim_ids"].append(fabricated_claim_id)
            group["claim_ids"].sort()
    with pytest.raises(ValueError, match=r"source binding|producer|inventory"):
        _owner("polisyos.scientist.evidence.claims.posture").validate_posture_register(
            _rebind_payload_digest(invented)
        )

    fabricated_fixed = register.model_dump(mode="json")
    identity_row = next(
        item for item in fabricated_fixed["claims"] if item["subject"] == "system_identity"
    )
    identity_row["family"] = "fabricated_fixed_semantics"
    identity_row["source_bindings"][0]["family"] = "fabricated_fixed_semantics"
    with pytest.raises(ValueError, match=r"fixed semantic|typed artifact basis"):
        _owner("polisyos.scientist.evidence.claims.posture").validate_posture_register(
            _rebind_payload_digest(fabricated_fixed)
        )

    debt_path = repo / DEBT_REGISTER_PATH
    debt_text = debt_path.read_text(encoding="utf-8")
    debt_lines = debt_text.splitlines()
    custody_index = next(
        index
        for index, line in enumerate(debt_lines)
        if line.startswith("| `DS11-PUBLISHED-SIGNATURE-WATCHER`")
    )
    debt_lines[custody_index] = debt_lines[custody_index].replace(
        "`team-runtime`", "`team-fabricated`", 1
    )
    fabricated_source = "\n".join(debt_lines) + "\n"
    assert fabricated_source != debt_text
    debt_path.write_text(fabricated_source, encoding="utf-8")
    with pytest.raises(ValueError, match=r"appointment source|accepted receipt"):
        _checker().compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)


def test_custody_row_bytes_are_recomputed_while_markers_stay_fixed(tmp_path: Path) -> None:
    """Project appointment status, then reject bytes changed beneath fixed markers."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    register, _ = _checker().compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    authored = register.model_dump(mode="json")
    custody = next(
        item for item in authored["claims"] if item["subject"] == "universal_custody_commitment"
    )
    assert custody["effective_state"] == "blocked"
    assert {
        source["debt_id"]: source["status"] for source in authored["custody_appointment_sources"]
    } == {
        "DS11-CLAIM-LIFECYCLE-ORCHESTRATION": "blocked",
        "DS11-PUBLIC-SIGNATURE-POPULATION": "open",
        "DS11-PUBLISHED-SIGNATURE-WATCHER": "closed",
    }
    bindings = {binding["prerequisite_refs"][0]: binding for binding in custody["source_bindings"]}
    assert bindings["DS11-CLAIM-LIFECYCLE-ORCHESTRATION"]["source_state"] == "blocked"
    assert bindings["DS11-PUBLIC-SIGNATURE-POPULATION"]["source_state"] == "planned"
    assert bindings["DS11-PUBLISHED-SIGNATURE-WATCHER"]["source_state"] == "blocked"
    assert bindings["DS11-CLAIM-LIFECYCLE-ORCHESTRATION"]["limitation_refs"] == [
        "Blocked prerequisite: DS11-CLAIM-LIFECYCLE-ORCHESTRATION"
    ]
    assert bindings["DS11-PUBLISHED-SIGNATURE-WATCHER"]["limitation_refs"] == [
        "Closed appointment lacks an admitted closure receipt: DS11-PUBLISHED-SIGNATURE-WATCHER"
    ]
    marker_snapshot = tuple(
        (binding["owner"]["owner"], binding["owner"]["source_ref"], binding["closure_signal"])
        for binding in custody["source_bindings"]
    )
    source = authored["custody_appointment_sources"][0]
    source["source_content"] += " "
    assert marker_snapshot == tuple(
        (binding["owner"]["owner"], binding["owner"]["source_ref"], binding["closure_signal"])
        for binding in custody["source_bindings"]
    )

    with pytest.raises(ValueError, match=r"custody|appointment|source bytes"):
        posture.validate_posture_register(_rebind_payload_digest(authored))


def test_architecture_workflow_runs_trust_posture_guardrail() -> None:
    """Require CI to execute the semantic posture file after architecture guardrails."""
    workflow = yaml.safe_load(
        (REPO_ROOT / "ops/ci/templates/workflows/arch.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["import-gate"]["steps"]
    architecture_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Verify architecture guardrails"
    )
    assert steps[architecture_index + 1] == {
        "name": "Verify trust claim posture",
        "run": "uv run pytest tests/repo_quality/tools/test_trust_claim_posture.py -q",
    }


def test_marker_preserving_byte_mutation_and_unknown_verifier_fail_closed(
    tmp_path: Path,
) -> None:
    """Catch prefix/nonempty marker checks that ignore admitted bytes and verifier identity."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    checker = _checker()
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    register, payload = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    row = next(item for item in register.claims if item.subject == "system_identity")
    binding = row.source_bindings[0]

    changed_sources = tuple(
        member.model_copy(update={"content_digest": "sha256:" + "0" * 64})
        if member.path == binding.coordinate.path
        else member
        for member in register.admitted_sources
    )
    state, blockers, _ = posture.evaluate_claim_posture(
        (binding,),
        subject=row.subject,
        family=row.family,
        register_as_of=FROZEN_AS_OF,
        identity_boundary=register.identity_boundary,
        admitted_sources=changed_sources,
        admitted_verifiers=register.admitted_verifiers,
    )
    assert state == "blocked"
    assert {
        "DS11-SOURCE-CONTENT-NOT-BOUND",
        "DS11-EVIDENCE-NOT-INDEPENDENTLY-BOUND",
    } <= set(blockers)

    evidence = binding.evidence_bindings[0]
    unknown = evidence.model_copy(
        update={
            "verifier_ref": "verifier:unknown-but-nonempty",
            "verifier_provenance_ref": "provenance:unknown-but-nonempty",
        }
    )
    unknown_binding = binding.model_copy(
        update={"evidence_bindings": (unknown,), "evidence_refs": (unknown.ref,)}
    )
    state, blockers, _ = posture.evaluate_claim_posture(
        (unknown_binding,),
        subject=row.subject,
        family=row.family,
        register_as_of=FROZEN_AS_OF,
        identity_boundary=register.identity_boundary,
        admitted_sources=register.admitted_sources,
        admitted_verifiers=register.admitted_verifiers,
    )
    assert state == "blocked"
    assert "DS11-EVIDENCE-NOT-INDEPENDENTLY-BOUND" in blockers

    authored = register.model_dump(mode="json")
    authored_row = next(item for item in authored["claims"] if item["subject"] == row.subject)
    authored_row["source_bindings"][0]["evidence_bindings"][0]["verifier_ref"] = (
        "verifier:unknown-but-nonempty"
    )
    with pytest.raises(
        ValueError,
        match=r"fixed semantic|typed artifact basis|authored effective posture",
    ):
        posture.validate_posture_register(authored)

    identity_path = repo / IDENTITY_PATH
    identity_path.write_bytes(identity_path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match=r"DS11-GENERATED-DRIFT|ratified identity basis"):
        checker.validate_register_against_live_sources(
            payload,
            repo_root=repo,
            register_as_of=FROZEN_AS_OF,
        )
    identity_path.write_bytes(
        identity_path.read_bytes().replace(b"epistemic custodian", b"chat assistant")
    )
    with pytest.raises(ValueError, match="ratified identity basis"):
        checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)


@pytest.mark.parametrize(
    "case",
    [
        "page_receipt",
        "accessibility_selector",
        "denied_receipt_counts",
        "coordinated_source_omission",
    ],
)
def test_admission_replays_evidence_content_and_complete_source_receipts(case: str) -> None:
    """Reject internally re-authored evidence and a stale complete-set receipt."""
    artifact = REPO_ROOT / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    if case == "page_receipt":
        receipt = payload["page_a11y_receipt"]
        receipt["passed"] = 24
        receipt["failed"] = 0
        receipt["failures"] = []
    elif case == "accessibility_selector":
        accessibility = payload["accessibility_document"]
        selector = next(item for item in accessibility["bindings"] if item["key"] == "audit_type")
        selector["value"] = "external audit"
    elif case == "denied_receipt_counts":
        payload["ast_derivation"]["may_not_use_for_raw_file_count"] += 1
        payload["token_derivation"]["may_not_use_for_raw_file_count"] += 1
    else:
        omitted_path = "src/polisyos/core/contracts/rule_evolution.py"
        omitted_ids = {
            row["claim_id"]
            for row in payload["claims"]
            if any(
                binding["coordinate"]["path"] == omitted_path for binding in row["source_bindings"]
            )
        }
        assert omitted_ids
        payload["source_inventory"] = [
            row for row in payload["source_inventory"] if row["path"] != omitted_path
        ]
        payload["admitted_sources"] = [
            member for member in payload["admitted_sources"] if member["path"] != omitted_path
        ]
        payload["claims"] = [row for row in payload["claims"] if row["claim_id"] not in omitted_ids]
        for group in payload["projection_groups"]:
            group["claim_ids"] = [
                claim_id for claim_id in group["claim_ids"] if claim_id not in omitted_ids
            ]

    posture = _owner("polisyos.scientist.evidence.claims.posture")
    with pytest.raises(ValueError, match=r"evidence|receipt|derivation|source inventory"):
        posture.validate_posture_register(_rebind_root_digests(payload))


@pytest.mark.parametrize(
    "case",
    ["symbol", "column", "use_kind", "field_name", "values", "order", "denied_only"],
)
def test_denied_site_receipts_bind_full_coordinates_and_values(case: str) -> None:
    """Reject coordinated denied-site forgery that preserves aggregate counts."""
    artifact = REPO_ROOT / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    for receipt_name in ("ast_derivation", "token_derivation"):
        sites = payload[receipt_name]["may_not_use_for_sites"]
        if case == "symbol":
            sites[0]["coordinate"]["symbol"] = "fabricated_symbol"
        elif case == "column":
            sites[0]["coordinate"]["column"] += 17
        elif case == "use_kind":
            sites[0]["coordinate"]["use_kind"] = "consumer"
        elif case == "field_name":
            sites[0]["coordinate"]["field_name"] = "authoritative_for"
        elif case == "values":
            sites[0]["values"] = ["claim_authority"]
        elif case == "order":
            sites[0], sites[1] = sites[1], sites[0]
        else:
            denied_only = next(
                site
                for site in sites
                if site["coordinate"]["path"] == "src/polisyos/core/contracts/search.py"
            )
            denied_only["coordinate"]["symbol"] = "fabricated_denied_only_symbol"

    posture = _owner("polisyos.scientist.evidence.claims.posture")
    with pytest.raises(ValueError, match=r"may_not_use_for|derivation|source"):
        posture.validate_posture_register(_rebind_payload_digest(payload))


@pytest.mark.parametrize("case", ["omitted", "duplicated"])
def test_machine_freshness_limitation_has_exact_cardinality(case: str) -> None:
    """Reject omission or padding of MACHINE's live-freshness limitation."""
    artifact = REPO_ROOT / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    limitation = payload["machine_admission_boundary"]["limitation_refs"][0]
    payload["machine_admission_boundary"]["limitation_refs"] = (
        [] if case == "omitted" else [limitation, limitation]
    )
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    with pytest.raises(ValueError, match=r"machine_admission_boundary|limitation_refs|tuple"):
        posture.validate_posture_register(_rebind_payload_digest(payload))


@pytest.mark.parametrize("case", ["literal_value", "new_occurrence"])
def test_live_check_recomputes_denied_source_bytes_and_free_growth(
    tmp_path: Path,
    capsys,
    case: str,
) -> None:
    """Keep MACHINE markers inert when the CI-owned filesystem bytes change."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    new_path = repo / "src/polisyos/new_denied_source.py"
    new_path.write_text('"""Initially outside the denied raw set."""\n', encoding="utf-8")
    checker = _checker()
    register, payload = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    target = repo / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    assert (
        checker.main(
            ["--repo-root", str(repo), "--register-as-of", FROZEN_AS_OF.isoformat(), "--check"]
        )
        == 0
    )
    capsys.readouterr()
    frozen_output = target.read_bytes()

    if case == "literal_value":
        source = repo / "src/polisyos/example.py"
        original = source.read_text(encoding="utf-8")
        changed = original.replace("publication_authority", "fabricated_authority")
        assert changed != original
        source.write_text(changed, encoding="utf-8")
    else:
        new_path.write_text(
            '"""A newly declared denied-purpose producer."""\n\n'
            "class NewDeniedProducer:\n"
            '    may_not_use_for = ("new_denied_purpose",)\n',
            encoding="utf-8",
        )

    exit_code = checker.main(
        [
            "--repo-root",
            str(repo),
            "--register-as-of",
            FROZEN_AS_OF.isoformat(),
            "--check",
            "--json",
        ]
    )
    output = capsys.readouterr().out
    report = json.loads(output)
    assert exit_code == 1
    assert "Traceback (most recent call last)" not in output
    assert report["verdict"] == "FAIL"
    assert report["measurement"]["complete_verdict"] is True
    assert "DS11-GENERATED-DRIFT" in report["error"]
    assert report["write_set"] == []
    assert target.read_bytes() == frozen_output
    live, _ = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    assert live.payload_digest != register.payload_digest
    if case == "new_occurrence":
        assert any(
            site.coordinate.path == "src/polisyos/new_denied_source.py"
            and site.values == ("new_denied_purpose",)
            for site in live.ast_derivation.may_not_use_for_sites
        )


@pytest.mark.parametrize(
    ("owner", "failure_code", "input_path"),
    [
        (
            "producer_metadata",
            "DS11-PRODUCER-METADATA",
            "src/polisyos/example.py",
        ),
        ("identity", "DS11-IDENTITY-BOUNDARY-CONTRACT", IDENTITY_PATH),
        ("custody", "DS11-CUSTODY-APPOINTMENT-CONTRACT", DEBT_REGISTER_PATH),
        ("accessibility", "DS11-ACCESSIBILITY-CONTRACT", A11Y_PATH),
        (
            "page_receipt",
            "DS11-PAGE-A11Y-RECEIPT-CONTRACT",
            f"{PAGE_RECEIPT_PATH}/receipt.json",
        ),
        (
            "generated_family",
            "DS11-GENERATED-FAMILY-CONTRACT",
            GENERATED_MANIFEST_PATH,
        ),
    ],
)
@pytest.mark.parametrize("compact", [False, True])
def test_cli_transports_present_owner_predicate_failures(
    tmp_path: Path,
    capsys,
    owner: str,
    failure_code: str,
    input_path: str,
    compact: bool,
) -> None:
    """Every registered owner rejects measured invalid evidence as FAIL, not UNRUN."""
    checker = _checker()
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    mode = "--check-sources"
    if owner == "producer_metadata":
        probe = repo / "src/polisyos/example.py"
        original = probe.read_text(encoding="utf-8")
        malformed_duplicate = (
            '\ntrust_claim_posture = {"schema_version": '
            '"policyos.trust.producer_posture.v1", "subject": "example_claim", '
            '"source_state": "planned", "owner": "team-example", '
            '"closure_signal": "uv run pytest tests/example.py -q"}\n'
        )
        probe.write_text(original + malformed_duplicate + malformed_duplicate, encoding="utf-8")
    elif owner == "identity":
        identity = repo / IDENTITY_PATH
        identity.write_text(
            identity.read_text(encoding="utf-8").replace(
                "## 1. The decision in one sentence",
                "## 1. Removed identity heading",
            ),
            encoding="utf-8",
        )
    elif owner == "custody":
        custody = repo / DEBT_REGISTER_PATH
        custody.write_bytes(custody.read_bytes().replace(b"team-scientist", b"team-forged"))
    elif owner == "accessibility":
        _write_accessibility_document(repo)
        accessibility = repo / A11Y_PATH
        accessibility.write_bytes(accessibility.read_bytes() + b"Changed after its body digest.\n")
    elif owner == "page_receipt":
        receipt_root = _copy_page_receipt(repo)
        receipt = receipt_root / "receipt.json"
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        payload["raw_receipts"]["results_sha256"] = "0" * 64
        receipt.write_text(json.dumps(payload), encoding="utf-8")
    else:
        manifest = _write_generated_manifest(repo)
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                'stale_output_behavior = "fail"',
                'stale_output_behavior = "warn"',
            ),
            encoding="utf-8",
        )
        mode = "--write"

    command = ["--repo-root", str(repo), mode]
    if owner == "generated_family":
        command.extend(["--output-root", str(repo), "--write-generated-reference"])
    if compact:
        command.append("--json")
    exit_code = checker.main(command)
    output = capsys.readouterr().out
    report = json.loads(output)
    assert exit_code == 1
    assert "Traceback (most recent call last)" not in output
    assert report["verdict"] == "FAIL"
    assert report["failure_code"] == failure_code
    assert report["measurement"]["complete_verdict"] is True
    assert report["measurement"]["finding_coverage"].startswith("decisive predicate failure")
    assert any(
        item["path"] == input_path
        and item["operation"] == "read_bytes"
        and item["status"] == "read"
        for item in report["measurement"]["inputs"]
    )
    if owner == "generated_family":
        assert report["declared_outputs"] == [
            checker._OUTPUT_PATH.as_posix(),
            checker._GENERATED_REFERENCE_PATH.as_posix(),
        ]
        assert report["write_attempted"] is True
        assert report["write_set_complete"] is False
        assert report["write_set"] == [
            "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
        ]
    else:
        assert report["write_attempted"] is False
        assert report["write_set_complete"] is True
        assert report["write_set"] == []


@pytest.mark.parametrize("compact", [False, True])
def test_cli_fails_before_reading_page_receipt_member_escaping_its_root(
    tmp_path: Path,
    capsys,
    monkeypatch,
    compact: bool,
) -> None:
    """A receipt symlink escape is a measured FAIL without reading outside bytes."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    receipt_root = _copy_page_receipt(repo)
    escaped = tmp_path / "outside-results.json"
    escaped.write_text('{"outside": true}', encoding="utf-8")
    member = receipt_root / "run-1/results.json"
    member.unlink()
    member.symlink_to(escaped)

    checker = _checker()
    original_read = filesystem.measured_read_bytes
    outside_reads: list[str] = []

    def guarded_read(path: Path) -> bytes:
        if path.resolve() == escaped.resolve():
            outside_reads.append(str(path))
            raise PermissionError("outside receipt member must not be read")
        return original_read(path)

    monkeypatch.setattr(filesystem, "measured_read_bytes", guarded_read)
    command = ["--repo-root", str(repo), "--check-sources"]
    if compact:
        command.append("--json")
    exit_code = checker.main(command)
    output = capsys.readouterr().out
    report = json.loads(output)

    assert exit_code == 1
    assert "Traceback (most recent call last)" not in output
    assert report["verdict"] == "FAIL"
    assert report["failure_code"] == "DS11-PAGE-A11Y-RECEIPT-CONTRACT"
    assert report["failure_stage"] == "page_a11y_member_containment"
    assert report["measurement"]["complete_verdict"] is True
    assert outside_reads == []
    assert escaped.read_text(encoding="utf-8") == '{"outside": true}'


def test_nonperformance_verifiers_cannot_mint_grounded_performance(
    tmp_path: Path,
) -> None:
    """Catch subject relabeling that turns admitted non-performance evidence into support."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    _write_accessibility_document(repo)
    _copy_page_receipt(repo)
    checker = _checker()
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    register, _ = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    assert tuple(verifier.verifier_kind for verifier in register.admitted_verifiers) == (
        "accessibility_document_derivation",
        "identity_boundary_derivation",
        "page_a11y_receipt_derivation",
    )
    predicates = tuple(
        posture.SupportPredicate(
            kind=kind,
            satisfied=True,
            establishment_class="independently_reconciled",
            evidence_refs=(f"evidence:{kind}",),
            issue_code=None,
        )
        for kind in posture.REQUIRED_SUPPORT_PREDICATES
    )

    observed: dict[str, object] = {}
    for verifier in register.admitted_verifiers:
        relabeled = posture.EvidenceBinding(
            ref=verifier.content_ref,
            content_digest=verifier.content_digest,
            subject_binding="grounded_performance",
            verifier_ref=verifier.ref,
            verifier_provenance_ref=verifier.provenance_ref,
            establishment_class="independently_reconciled",
            source_as_of=FROZEN_AS_OF,
            supersession_ref=None,
        )
        observed[verifier.verifier_kind] = posture.compose_effective_state(
            ("supported",),
            support_predicates=predicates,
            family="grounded_performance",
            governed_performance_prerequisite=relabeled,
            admitted_sources=register.admitted_sources,
            admitted_verifiers=register.admitted_verifiers,
            register_as_of=FROZEN_AS_OF,
        )
    assert observed == {
        "accessibility_document_derivation": "blocked",
        "identity_boundary_derivation": "blocked",
        "page_a11y_receipt_derivation": "blocked",
    }

    identity_row = next(item for item in register.claims if item.subject == "system_identity")
    identity_binding = identity_row.source_bindings[0]
    identity_evidence = identity_binding.evidence_bindings[0].model_copy(
        update={"subject_binding": "grounded_performance"}
    )
    forged_binding = identity_binding.model_copy(
        update={
            "subject": "grounded_performance",
            "family": "grounded_performance",
            "authoritative_for": ("grounded_performance",),
            "authority_purpose": "grounded_performance",
            "evidence_refs": (identity_evidence.ref,),
            "evidence_bindings": (identity_evidence,),
            "limitation_refs": (),
        }
    )
    with pytest.raises(ValueError, match="fixed semantic subject set"):
        posture.build_posture_register(
            register_as_of=FROZEN_AS_OF,
            admitted_sources=register.admitted_sources,
            ast_derivation=register.ast_derivation,
            token_derivation=register.token_derivation,
            may_not_use_for_denied_only_sites=register.may_not_use_for_denied_only_sites,
            identity_boundary=register.identity_boundary,
            custody_appointment_sources=register.custody_appointment_sources,
            accessibility_document=register.accessibility_document,
            page_a11y_receipt=register.page_a11y_receipt,
            source_inventory=register.source_inventory,
            source_bindings=(forged_binding,),
        )


def test_live_accessibility_projection_index_binds_the_unchanged_audit_body() -> None:
    """Catch removal, rebinding, or purpose widening of the live audit projection index."""
    binding = _checker().derive_accessibility_document(REPO_ROOT)

    assert binding.body_digest == (
        "sha256:0e4a0280ab30e1c69cb373d438906aa50d36bd9765ec36e533b6fea1a7df93f0"
    )
    assert {item.key for item in binding.bindings} == {
        "assessment_owner",
        "audit_type",
        "evaluation_scope",
        "external_countersign_status",
        "internal_pre_audit_status",
        "product_under_review",
        "source_as_of",
    }
    assert tuple(item.purpose for item in binding.authoritative_for) == (
        "historical_internal_accessibility_pre_audit",
    )
    assert tuple(item.purpose for item in binding.may_not_use_for) == (
        "current_accessibility_conformance",
        "external_accessibility_certification",
    )


def test_accessibility_limitation_ignores_markdown_wrap_but_binds_exact_words(
    tmp_path: Path,
) -> None:
    """Catch literal-line proxies or acceptance of a semantically changed limitation."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    original_body = _write_accessibility_document(repo)
    path = repo / A11Y_PATH
    original_digest = sha256(original_body).hexdigest()
    wrapped_body = original_body.replace(
        b"It does not replace the planned third-party countersign.",
        b"It does not replace the planned\nthird-party countersign.",
    )
    wrapped_digest = sha256(wrapped_body).hexdigest()
    path.write_bytes(
        path.read_bytes()
        .replace(original_digest.encode(), wrapped_digest.encode())
        .replace(original_body, wrapped_body)
    )

    binding = _checker().derive_accessibility_document(repo)
    assert binding.limitation_refs == ("It does not replace the planned third-party countersign.",)

    mutated_body = wrapped_body.replace(b"does not replace", b"does not supersede")
    mutated_digest = sha256(mutated_body).hexdigest()
    path.write_bytes(
        path.read_bytes()
        .replace(wrapped_digest.encode(), mutated_digest.encode())
        .replace(wrapped_body, mutated_body)
    )
    with pytest.raises(ValueError, match="accessibility limitation"):
        _checker().derive_accessibility_document(repo)


def test_accessibility_frontmatter_is_strictly_bound_to_complete_body(tmp_path: Path) -> None:
    """Catch frontmatter surviving removal or duplication of its cited body fact."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    body = _write_accessibility_document(repo)
    checker = _checker()
    binding = checker.derive_accessibility_document(repo)
    assert binding.body_digest == "sha256:" + sha256(body).hexdigest()
    assert binding.source_as_of == date(2026, 4, 22)
    assert all(item.establishment_class == "recomputed" for item in binding.bindings)
    assert all(item.byte_end > item.byte_start for item in binding.bindings)
    register, _ = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    historical = next(
        row
        for row in register.claims
        if row.subject == "historical_internal_accessibility_pre_audit"
    )
    assert historical.effective_state == "blocked"
    assert "DS11-JURISDICTION-NOT-ESTABLISHED" in historical.blocker_codes
    historical_binding = historical.source_bindings[0]
    assert historical_binding.content_digest == binding.content_digest
    assert historical_binding.evidence_bindings[0].content_digest == binding.content_digest
    path = repo / A11Y_PATH
    path.write_bytes(path.read_bytes().replace(b"Internal pre-audit complete", b"Removed fact"))
    with pytest.raises(ValueError, match=r"body|selector|digest"):
        checker.derive_accessibility_document(repo)


def test_page_receipt_recomputes_all_five_files_and_rejects_authored_drift(
    tmp_path: Path,
) -> None:
    """Catch trust in authored receipt counts, identities, digests, or replay claims."""
    repo = tmp_path / "repo"
    receipt_root = _copy_page_receipt(repo)
    checker = _checker()
    receipt = checker.derive_page_a11y_receipt(repo)
    assert (receipt.collected, receipt.passed, receipt.failed, receipt.skipped) == (
        24,
        20,
        4,
        0,
    )
    assert len(receipt.admitted_sources) == 5
    assert receipt.replay_establishment == "not_established"
    assert {item.issue_signature for item in receipt.failures} == {
        "axe:dlitem",
        "accessible_name:Open run",
        "accessible_name:Export JSON",
    }
    normalized_path = receipt_root / "receipt.json"
    normalized = json.loads(normalized_path.read_text())
    normalized["result"]["passed"] = 21
    normalized_path.write_text(json.dumps(normalized), encoding="utf-8")
    with pytest.raises(ValueError, match=r"receipt|passed|recompute"):
        checker.derive_page_a11y_receipt(repo)


@pytest.mark.parametrize(
    ("field", "mutated"),
    [
        ("policy_source_base_commit", "0" * 40),
        ("command", "corepack pnpm test --reporter=json"),
    ],
)
def test_page_receipt_rejects_authority_metadata_drift(
    tmp_path: Path,
    field: str,
    mutated: str,
) -> None:
    """Bind the historical receipt to its exact base and replay command."""
    repo = tmp_path / "repo"
    receipt_root = _copy_page_receipt(repo)
    normalized_path = receipt_root / "receipt.json"
    normalized = json.loads(normalized_path.read_text())
    normalized[field] = mutated
    normalized_path.write_text(json.dumps(normalized), encoding="utf-8")

    with pytest.raises(ValueError, match=r"authority|command|base|metadata"):
        _checker().derive_page_a11y_receipt(repo)


def test_generated_family_probe_and_narrow_reference_writer_are_scratch_bounded(
    tmp_path: Path,
) -> None:
    """Catch incomplete C02 seams, output escape, or broad reference regeneration."""
    checker = _checker()
    family = checker.validate_generated_family(REPO_ROOT)
    assert family.default_freshness_check is True
    assert family.stale_output_behavior == "fail"
    assert family.outputs == ("apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json",)
    assert sum("{output_root}" in item for item in family.output_probe_command) == 1

    output_root = tmp_path / "probe"
    observed = checker.run_generated_family_output_probe(
        REPO_ROOT,
        source_root=tmp_path / "source",
        output_root=output_root,
    )
    assert observed == family.outputs
    assert (output_root / family.outputs[0]).read_bytes() == (
        REPO_ROOT / family.outputs[0]
    ).read_bytes()
    reference_root = tmp_path / "reference"
    written = checker.write_generated_reference(REPO_ROOT, output_root=reference_root)
    assert written == reference_root / "docs/reference/generated-artifacts.md"
    guardrails = _owner("tools.devx.architecture.guardrails")
    expected = guardrails.render_generated_artifacts_markdown(
        guardrails._parse_generated_artifacts(REPO_ROOT / GENERATED_MANIFEST_PATH)
    ).encode()
    assert written.read_bytes() == expected
    assert {
        path.relative_to(reference_root).as_posix()
        for path in reference_root.rglob("*")
        if path.is_file()
    } == {"docs/reference/generated-artifacts.md"}


def test_generated_family_probe_executes_the_declared_command(tmp_path: Path) -> None:
    """Catch bypassing a broken executable while retaining accepted marker arguments."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    manifest = _write_generated_manifest(repo)
    checker = _checker()
    original_command = checker.validate_generated_family(repo).output_probe_command
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            'output_probe_command = ["uv",',
            'output_probe_command = ["ds11-command-does-not-exist",',
        ),
        encoding="utf-8",
    )
    mutated_command = checker.validate_generated_family(repo).output_probe_command
    assert original_command[0] == "uv"
    assert mutated_command[0] == "ds11-command-does-not-exist"
    assert mutated_command[1:] == original_command[1:]

    with pytest.raises(ValueError, match=r"executable|command|available"):
        checker.run_generated_family_output_probe(
            repo,
            source_root=tmp_path / "source",
            output_root=tmp_path / "probe",
        )


@pytest.mark.parametrize("escape_side", ["expected", "candidate", "inside", "command_failed"])
def test_generated_family_probe_contains_both_byte_inputs_before_read(
    tmp_path: Path, monkeypatch, escape_side: str
) -> None:
    """Reject same-byte links outside either admitted root; preserve the in-root control."""
    checker = _checker()
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    _write_generated_manifest(repo)
    relative = Path("apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json")
    expected = repo / relative
    expected.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-identical-output.json"
    same_bytes = b'{"schema_version":"test"}\n'
    outside.write_bytes(same_bytes)
    if escape_side == "expected":
        expected.symlink_to(outside)
    else:
        expected.write_bytes(same_bytes)

    guardrails = _owner("tools.devx.architecture.guardrails")

    def prepare_source(_repo: Path, destination: Path, *, families) -> None:
        assert len(families) == 1
        assert families[0].family_id == "trust-claim-posture-register"
        assert families[0].probe_required_paths == (
            repo / "architecture/policies/directory_contracts.toml",
        )
        destination.mkdir(parents=True)

    def run_command(command, **_kwargs):
        if escape_side == "command_failed":
            return type("Completed", (), {"returncode": 7})()
        output = Path(command[command.index("--output-root") + 1])
        candidate = output / relative
        candidate.parent.mkdir(parents=True, exist_ok=True)
        if escape_side == "candidate":
            candidate.symlink_to(outside)
        else:
            candidate.write_bytes(same_bytes)
        return type("Completed", (), {"returncode": 0})()

    monkeypatch.setattr(guardrails, "_copy_isolated_probe_source", prepare_source)
    monkeypatch.setattr(guardrails, "_snapshot_filesystem_tree", lambda _root: {})
    monkeypatch.setattr(checker.shutil, "which", lambda *_args, **_kwargs: "/bin/true")
    monkeypatch.setattr(checker.subprocess, "run", run_command)
    original_read = filesystem.measured_read_bytes
    reads: list[Path] = []

    def record_read(path: Path) -> bytes:
        reads.append(path.resolve())
        return original_read(path)

    monkeypatch.setattr(filesystem, "measured_read_bytes", record_read)
    source_root = tmp_path / "source"
    output_root = tmp_path / "probe"

    if escape_side == "inside":
        observed = checker.run_generated_family_output_probe(
            repo, source_root=source_root, output_root=output_root
        )
        assert observed == (relative.as_posix(),)
        assert expected.resolve() in reads
        assert (output_root / relative).resolve() in reads
    elif escape_side == "command_failed":
        with pytest.raises(checker._PostureInspectionError) as failure:
            checker.run_generated_family_output_probe(
                repo, source_root=source_root, output_root=output_root
            )
        assert failure.value.stage == "generated_family_output_command"
        assert outside.resolve() not in reads
    else:
        with pytest.raises(checker._PosturePredicateError) as failure:
            checker.run_generated_family_output_probe(
                repo, source_root=source_root, output_root=output_root
            )
        expected_stage = (
            "generated_family_expected_containment"
            if escape_side == "expected"
            else "generated_family_candidate_containment"
        )
        assert failure.value.stage == expected_stage
        assert outside.resolve() not in reads


def test_live_generated_family_is_the_default_freshness_persistence_bridge() -> None:
    """Catch removal or weakening of the live generated-committed family."""
    family = _checker().validate_generated_family(REPO_ROOT)

    assert family.family_id == "trust-claim-posture-register"
    assert family.lifecycle == "generated_committed"
    assert family.stale_output_behavior == "fail"
    assert family.default_freshness_check is True
    assert family.outputs == ("apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json",)
    assert tuple(path.relative_to(REPO_ROOT).as_posix() for path in family.probe_input_roots) == (
        "src",
        "tools",
        "architecture",
        "apps/runtime-dashboard/src/features/trust",
    )
    assert tuple(
        path.relative_to(REPO_ROOT).as_posix() for path in family.probe_required_paths
    ) == (
        "pyproject.toml",
        "uv.lock",
        "architecture/generated_artifacts.toml",
        "architecture/policies/directory_contracts.toml",
        IDENTITY_PATH,
        A11Y_PATH,
        DEBT_REGISTER_PATH,
        f"{PAGE_RECEIPT_PATH}/environment-after.json",
        f"{PAGE_RECEIPT_PATH}/environment-before.json",
        f"{PAGE_RECEIPT_PATH}/receipt.json",
        f"{PAGE_RECEIPT_PATH}/run-1/.last-run.json",
        f"{PAGE_RECEIPT_PATH}/run-1/results.json",
    )
    assert family.probe_runtime_paths == ()
    assert "--write" in family.output_probe_command
    assert "--output-root" in family.output_probe_command


def test_c02_cli_flags_default_date_and_repo_root_writer_work_in_scratch(
    tmp_path: Path,
) -> None:
    """Catch required-date drift or missing combined writer/reference CLI flags."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    _write_generated_manifest(repo)
    receipt_root = _copy_page_receipt(repo)
    checker = _checker()
    assert checker.main(["--repo-root", str(repo), "--check-a11y-receipt"]) == 0
    assert (
        checker.main(
            [
                "--repo-root",
                str(repo),
                "--write",
                "--write-generated-reference",
            ]
        )
        == 0
    )
    assert (repo / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json").is_file()
    assert (repo / "docs/reference/generated-artifacts.md").is_file()
    assert receipt_root.is_dir()


def test_unbound_manages_your_cases_copy_fails_identity_check() -> None:
    """Catch a copy mutation that accepts capability prose outside the sole renderer."""
    assert _checker().validate_claim_copy("manages your cases", source_row=None) == (
        "DS11-IDENTITY-COPY-UNBOUND",
    )
    assert _checker().validate_claim_copy("manages your cases", source_row=object()) == (
        "DS11-IDENTITY-COPY-UNBOUND",
    )


def test_internal_a11y_evidence_cannot_mint_external_certification() -> None:
    """Catch promotion of internal historical evidence to current certification."""
    result = _checker().evaluate_accessibility_evidence(
        evidence_kind="internal_pre_audit",
        requested_purpose="external_accessibility_certification",
        source_as_of=FROZEN_AS_OF,
        countersign_ref=None,
    )
    assert result.state == "blocked"
    assert "DS11-A11Y-CERTIFICATION-NOT-EARNED" in result.issue_codes
    novel = _checker().evaluate_accessibility_evidence(
        evidence_kind="self_attested_unknown",
        requested_purpose="external_accessibility_certification",
        source_as_of=date(2000, 1, 1),
        countersign_ref=None,
        register_as_of=FROZEN_AS_OF,
    )
    assert novel.state == "blocked"
    assert {
        "DS11-A11Y-EVIDENCE-KIND-UNKNOWN",
        "DS11-A11Y-EVIDENCE-STALE",
        "DS11-A11Y-CERTIFICATION-NOT-EARNED",
    } <= set(novel.issue_codes)


def test_metadata_without_independent_source_basis_cannot_support() -> None:
    """Catch authored P37 metadata being treated as independent establishment."""
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    predicates = tuple(
        posture.SupportPredicate(
            kind=kind,
            satisfied=True,
            establishment_class="institutionally_supplied",
            evidence_refs=("metadata:self-attested",),
            issue_code=None,
        )
        for kind in posture.REQUIRED_SUPPORT_PREDICATES
    )
    assert (
        posture.compose_effective_state(("supported",), support_predicates=predicates) == "blocked"
    )


def test_public_compilation_keeps_context_out_of_strict_nested_schema() -> None:
    """Prove facade dependencies never enter claims and nested extras still fail closed."""
    checker = _checker()
    posture = _owner("polisyos.scientist.evidence.claims.posture")
    _register, payload = checker.compile_claim_posture_register(
        REPO_ROOT, register_as_of=FROZEN_AS_OF
    )
    compiled = json.loads(payload)

    def has_dependencies_key(value: object) -> bool:
        if isinstance(value, dict):
            return "dependencies" in value or any(
                has_dependencies_key(item) for item in value.values()
            )
        if isinstance(value, list):
            return any(has_dependencies_key(item) for item in value)
        return False

    assert not has_dependencies_key(compiled)
    mutated = json.loads(payload)
    claims = mutated["claims"]
    assert isinstance(claims, list) and claims
    claims[0]["dependencies"] = {"authority_field": "may_not_use_for"}
    with pytest.raises(ValueError):
        posture.validate_posture_register(_rebind_payload_digest(mutated))


def test_declared_scope_assumption_is_limitation_not_support() -> None:
    """Catch a scope mutation that promotes an unadjudicated declaration."""
    result = _checker().evaluate_scope_assumption(
        scope_assumption="jurisdiction_neutral", adjudication_ref=None
    )
    assert result.state == "blocked"
    assert result.establishment_class == "not_established"
    assert result.limitations == ("Declared scope assumption: jurisdiction_neutral",)


def test_generator_is_byte_deterministic_and_scratch_bounded(
    tmp_path: Path,
) -> None:
    """Catch nondeterministic bytes, arbitrary filenames, or output-root escape."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    checker = _checker()
    first, first_bytes = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    second, second_bytes = checker.compile_claim_posture_register(repo, register_as_of=FROZEN_AS_OF)
    assert first == second
    assert first_bytes == second_bytes

    output_root = tmp_path / "output"
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()}
    written = checker.write_claim_posture_register(first, output_root=output_root)
    after = {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()}
    assert (
        written == output_root / "apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json"
    )
    assert after - before == {
        Path("output/apps/runtime-dashboard/public/atlas/trust-claim-posture.v1.json")
    }
    assert written.read_bytes() == first_bytes


def test_runtime_producer_evidence_binding_cannot_enter_posture_compiler(
    tmp_path: Path,
) -> None:
    """Reject runtime-origin rows at both pass and fail statuses in the compiler path."""
    repo = tmp_path / "repo"
    _copy_compiler_inputs(repo)
    checker = _checker()
    baseline_register, baseline_bytes = checker.compile_claim_posture_register(
        repo, register_as_of=FROZEN_AS_OF
    )
    runtime_dir = repo / "ops/migrations/runtime_state/run_records"
    runtime_dir.mkdir(parents=True)
    runtime_payloads = (
        _test_pass_runtime_registry("deficit.test-only-pass-runtime-binding"),
        _runtime_registry_with_unverified_legal_norm("deficit.fail-runtime-binding"),
    )
    assert [payload["status"] for payload in runtime_payloads] == ["pass", "fail"]
    for runtime_registry in runtime_payloads:
        assert runtime_registry["schema_version"] == SCHEMA_VERSION
        assert runtime_registry["registry_kind"] == REPORT_KIND
        (runtime_dir / "claim-registry.json").write_text(
            json.dumps(runtime_registry), encoding="utf-8"
        )
        compiled_register, compiled_bytes = checker.compile_claim_posture_register(
            repo, register_as_of=FROZEN_AS_OF
        )
        assert compiled_register == baseline_register
        assert compiled_bytes == baseline_bytes
        assert b"runtime-final-claim" not in compiled_bytes
        assert b"test-only-pass-runtime-binding" not in compiled_bytes
        assert b"fail-runtime-binding" not in compiled_bytes


def _assert_unverified_legal_norm_is_refused(payload: dict[str, object]) -> None:
    assert payload["status"] == "fail"
    issues = payload["issues"]
    assert isinstance(issues, list)
    assert any(
        isinstance(issue, dict)
        and issue.get("code") == "legal_source_relation_verification_not_established"
        and issue.get("legal_relation_refusal")
        == {
            "code": "legal_source_relation_verification_not_established",
            "status": "verification_missing",
        }
        for issue in issues
    )


def test_unverified_legal_norm_keeps_runtime_producer_status_fail() -> None:
    """Keep the current producer's legal-relation refusal independently observable."""
    _assert_unverified_legal_norm_is_refused(
        _runtime_registry_with_unverified_legal_norm("deficit.legal-refusal-only")
    )


def test_runtime_registry_payload_is_rejected_as_source_adapter() -> None:
    """Reject the runtime source kind even when a complete payload is pass-status test data."""
    runtime_payloads = (
        _test_pass_runtime_registry("deficit.test-only-pass-runtime-binding"),
        _runtime_registry_with_unverified_legal_norm("deficit.fail-runtime-binding"),
    )
    assert [payload["status"] for payload in runtime_payloads] == ["pass", "fail"]
    for runtime_registry in runtime_payloads:
        assert runtime_registry["schema_version"] == SCHEMA_VERSION
        assert runtime_registry["registry_kind"] == REPORT_KIND
        with pytest.raises(
            ValueError,
            match=r"^RuntimeClaimRegistry is per-run and unsupported as a posture adapter$",
        ):
            _sources().compile_source_adapter(runtime_registry)


@pytest.mark.parametrize(
    ("case", "annotation", "expected_role"),
    [
        ("pep604_union_annotation", "dict[str, int | float]", "carries_only"),
        ("bare_annotation", "dict", "carries_only"),
    ],
)
def test_type_annotation_syntax_is_not_semantic_operator_evidence(
    case: str, annotation: str, expected_role: str
) -> None:
    """A PEP 604 union in an annotation is type syntax, never a set operation.

    The AST owner walks the value and never the annotation, so it reports the carry
    correctly. Before the tokenizer excluded the annotation span, its ``|`` matched the
    set-operator evidence and every name in the statement read as a semantic use, which
    made the two derivations disagree on a file neither derivation had any real quarrel
    with. Both spellings must agree, and both must agree on ``carries_only``.
    """
    sources = _sources()
    checker = _checker()
    body = (
        "def f(batch):\n"
        '    report = {"authoritative_for": list(batch.authoritative_for)}\n'
        f"    metrics: {annotation} = {{'published': int(report['published'])}}\n"
        "    return metrics\n"
    )
    raw = body.encode("utf-8")
    member = sources.AdmittedSourceMember(
        path=f"{case}.py", content_digest="sha256:" + sha256(raw).hexdigest()
    )
    ast_row = sources._derive_ast_row(member, raw)
    token_row = checker._derive_token_row(member, raw)
    assert ast_row.role.value == expected_role
    assert token_row.role == ast_row.role


def test_fstring_payload_is_neither_punctuation_nor_semantic_operator() -> None:
    """A rendered parenthesis cannot hide a later denial or turn text into a gate."""
    sources = _sources()
    checker = _checker()
    denial = (
        b"class Evidence:\n"
        b"    def render(self):\n"
        b'        return f"({self.value}) "\n'
        b'    may_not_use_for: tuple[str, ...] = ("publication",)\n'
    )
    member = sources.AdmittedSourceMember(
        path="fstring_before_denial.py", content_digest="sha256:" + sha256(denial).hexdigest()
    )
    ast_sites = sources._derive_ast_denied_sites(member, denial)
    token_sites = checker._derive_token_row(member, denial).forbidden_sites
    assert len(ast_sites) == 1
    assert token_sites == ast_sites

    rendered_operator = (
        b'def render(authoritative_for):\n    text = f"{authoritative_for}=="\n    return text\n'
    )
    member = sources.AdmittedSourceMember(
        path="fstring_operator_text.py",
        content_digest="sha256:" + sha256(rendered_operator).hexdigest(),
    )
    ast_row = sources._derive_ast_row(member, rendered_operator)
    token_row = checker._derive_token_row(member, rendered_operator)
    assert ast_row.role.value == "carries_only"
    assert token_row.role == ast_row.role


@pytest.mark.parametrize(
    ("value", "expected_resolution"),
    [
        ('("narrow")', "runtime_bound"),
        ('("narrow",)', "resolved"),
        ('(("narrow",))', "resolved"),
        ('["narrow"]', "resolved"),
        ('("narrow" "scope",)', "resolved"),
        ('["narrow" "scope"]', "resolved"),
        ("Field(default=(()), frozen=True)", "resolved"),
        ('Field(default=("narrow"), frozen=True)', "runtime_bound"),
        ('Field(default=("narrow",) + ("scope",), frozen=True)', "runtime_bound"),
        ('Field(default_factory=lambda: ("narrow",), frozen=True)', "resolved"),
        ('("narrow",) + ("scope",)', "runtime_bound"),
    ],
)
def test_parenthesized_literal_requires_real_container_syntax(
    value: str, expected_resolution: str
) -> None:
    """Token evidence must not promote a parenthesized scalar into a tuple."""
    sources = _sources()
    checker = _checker()
    raw = f"class Claim:\n    authoritative_for = {value}\n".encode()
    member = sources.AdmittedSourceMember(
        path="parenthesized_literal.py", content_digest="sha256:" + sha256(raw).hexdigest()
    )
    ast_site = sources._derive_ast_row(member, raw).authoritative_sites[0]
    token_site = checker._derive_token_row(member, raw).authoritative_sites[0]
    assert ast_site.resolution == expected_resolution
    assert token_site == ast_site


def test_a_real_set_operation_still_reads_as_a_semantic_consumer() -> None:
    """Narrowing the false positive may not blind the true one.

    ``if authoritative_for | other:`` is a genuine set operation on the field, so both
    derivations must still classify it as a consumer. A repair that simply dropped ``|``
    from the operator evidence would pass the annotation case and silently lose this one.
    """
    sources = _sources()
    checker = _checker()
    raw = (
        b"def g(authoritative_for, other):\n"
        b"    if authoritative_for | other:\n"
        b"        return True\n"
        b"    return False\n"
    )
    member = sources.AdmittedSourceMember(
        path="real_set_operation.py", content_digest="sha256:" + sha256(raw).hexdigest()
    )
    ast_row = sources._derive_ast_row(member, raw)
    token_row = checker._derive_token_row(member, raw)
    assert ast_row.role.value == "consumes_only"
    assert token_row.role == ast_row.role
