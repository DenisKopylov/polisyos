from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef as CoreArtifactRef
from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.governance.passes.base import PassContext
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.ir.analytics.strategic import (
    EquilibriumSelectionSummary,
    EquilibriumSetSummary,
    MeanFieldEquilibriumCertificate,
    MeanFieldGraphSemantics,
    MeanFieldIdentificationSummary,
    MeanFieldInterventionKind,
    MeanFieldModelClass,
    MeanFieldMonotonicityType,
    MeanFieldPositivityStatus,
    MeanFieldSelectionRule,
    MeanFieldUniquenessStatus,
    MeanFieldWellPosednessSummary,
    PerformativeShiftSummary,
    PostAdaptationPolicyValueSummary,
    StrategicClosureSummary,
    StrategicResponseBundle,
    persist_equilibrium_selection_summary,
    persist_equilibrium_set_summary,
    persist_mean_field_equilibrium_certificate,
    persist_performative_shift_summary,
    persist_post_adaptation_policy_value_summary,
    persist_strategic_closure_summary,
    persist_strategic_response_bundle,
)
from polisyos.ir.registry.refs import ArtifactRefModel, MeanFieldEquilibriumCertificateRef
from polisyos.scientist.governance.passes.strategic_response_pass import StrategicResponsePass
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _artifact_ref(label: str, *, kind: str) -> ArtifactRefModel:
    return ArtifactRefModel.model_validate(
        {
            "artifact_id": f"sha256:{hashlib.sha256(label.encode('utf-8')).hexdigest()}",
            "kind": kind,
            "media_type": "application/json",
        }
    )


def _persist_bundle_with_child_modes(
    store: FileSystemCAS,
    *,
    bundle_mode: str,
    closure_mode: str | None,
    post_value_mode: str,
    post_value_metadata: dict[str, object] | None = None,
    performative_shift_ref: ArtifactRefModel | None = None,
    selection_dependence: str = "deterministic",
    selection_missing: bool = False,
    mfg_equilibrium_ref: ArtifactRefModel | None = None,
) -> ExperimentState:
    ir_store = ensure_ir_artifact_store(store)
    closure_ref = (
        _artifact_ref("missing-closure", kind="ir.strategic_closure_summary")
        if closure_mode is None
        else persist_strategic_closure_summary(
            ir_store,
            StrategicClosureSummary(
                fallback_mode=closure_mode,
                equilibrium_selection_dependence="deterministic",
            ),
        )
    )
    post_value_ref = persist_post_adaptation_policy_value_summary(
        ir_store,
        PostAdaptationPolicyValueSummary(
            fallback_mode=post_value_mode,
            point_value=1.2,
            metadata=post_value_metadata or {},
        ),
    )
    equilibrium_profiles = (
        () if mfg_equilibrium_ref is not None else ({"leader": "L1", "follower": "F1"},)
    )
    equilibrium_set_ref = persist_equilibrium_set_summary(
        ir_store,
        EquilibriumSetSummary(
            equilibrium_profiles=equilibrium_profiles,
            equilibrium_count=len(equilibrium_profiles),
        ),
    )
    selected_equilibrium_ref = None
    if bundle_mode != "blocked" and mfg_equilibrium_ref is None:
        selected_equilibrium_ref = (
            _artifact_ref("missing-selection", kind="ir.equilibrium_selection_summary")
            if selection_missing
            else persist_equilibrium_selection_summary(
                ir_store,
                EquilibriumSelectionSummary(
                    selected_equilibrium={"leader": "L1", "follower": "F1"},
                    equilibrium_selection_dependence=selection_dependence,
                ),
            )
        )
    bundle_ref = persist_strategic_response_bundle(
        ir_store,
        StrategicResponseBundle(
            causal_component_ref=_artifact_ref("causal", kind="ir.causal_effect_report"),
            strategic_closure_ref=ArtifactRefModel.model_validate(
                closure_ref.model_dump(mode="json")
            ),
            equilibrium_selection_dependence="deterministic",
            equilibrium_set_ref=ArtifactRefModel.model_validate(
                equilibrium_set_ref.model_dump(mode="json")
            ),
            selected_equilibrium_ref=selected_equilibrium_ref,
            mfg_equilibrium_ref=mfg_equilibrium_ref,
            post_adaptation_policy_value_ref=ArtifactRefModel.model_validate(
                post_value_ref.model_dump(mode="json")
            ),
            decomposition_status="exact",
            decomposition_certificate_ref=_artifact_ref(
                "decomposition", kind="ir.strategic_decomposition_certificate"
            ),
            anchor_equilibrium_ref=_artifact_ref("anchor", kind="ir.equilibrium_selection_summary"),
            performative_shift_ref=performative_shift_ref,
            fallback_mode=bundle_mode,
            blocked_reason="test_runtime_blocked" if bundle_mode == "blocked" else None,
        ),
    )
    return ExperimentState(
        run_id="run_strategic_persisted_modes",
        artifacts_index={
            "strategic_response_bundle_ref": CoreArtifactRef.model_validate(
                bundle_ref.model_dump(mode="json")
            )
        },
    )


def test_strategic_response_pass_blocks_blocked_fallback() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "blocked",
                    "equilibrium_selection_dependence": "runtime_precondition_blocked",
                    "blocked_reason": "missing_payoff_table",
                },
                "strategic_response_required": True,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_RESPONSE_BLOCKED"


def test_strategic_response_pass_warns_on_bounds_fallback() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "strategic_bounds",
                    "equilibrium_selection_dependence": "deterministic",
                    "multiplicity_note": None,
                }
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_RESPONSE_APPROXIMATE"


@pytest.mark.parametrize(
    "summary",
    [
        {"fallback_mode": "macro_abstracted", "decomposition_status": "exact"},
        {
            "fallback_mode": "exact_equilibrium",
            "closure_summary": {"mode": "macro_abstracted"},
        },
        {
            "fallback_mode": "exact_equilibrium",
            "closure_summary": {"fallback_mode": "macro_abstracted"},
        },
    ],
    ids=("macro-exact-decomposition", "closure-mode-conflict", "nested-fallback-conflict"),
)
def test_strategic_response_pass_blocks_macro_game_without_transfer_proof(
    summary: dict[str, object],
) -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={"strategic_response": summary},
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_macro_transfer_missing",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_GAME_TRANSFER_PROOF_MISSING"


@pytest.mark.parametrize(
    ("bundle_mode", "closure_mode", "post_value_mode", "expected_code"),
    [
        ("macro_abstracted", "exact_equilibrium", "exact_equilibrium", "transfer"),
        ("exact_equilibrium", "macro_abstracted", "exact_equilibrium", "transfer"),
        ("exact_equilibrium", "exact_equilibrium", "macro_abstracted", "transfer"),
        ("exact_equilibrium", "strategic_bounds", "exact_equilibrium", "mismatch"),
        ("exact_equilibrium", None, "exact_equilibrium", "invalid"),
        ("blocked", "exact_equilibrium", "macro_abstracted", "runtime-blocked"),
        ("exact_equilibrium", "exact_equilibrium", "exact_equilibrium", "pass"),
    ],
    ids=(
        "bundle-mode",
        "closure-mode",
        "post-value-mode",
        "non-macro-mismatch",
        "missing-closure",
        "blocked-bundle",
        "exact-control",
    ),
)
def test_strategic_response_pass_uses_core_selected_bundle_and_child_modes(
    tmp_path: Path,
    bundle_mode: str,
    closure_mode: str | None,
    post_value_mode: str,
    expected_code: str,
) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    experiment_state = _persist_bundle_with_child_modes(
        store,
        bundle_mode=bundle_mode,
        closure_mode=closure_mode,
        post_value_mode=post_value_mode,
    )
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "decomposition_status": "exact",
                },
                "artifacts_index": experiment_state.artifacts_index,
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_persisted_macro_transfer_missing",
        )
    )

    expected_issue_code = {
        "transfer": "STRATEGIC_GAME_TRANSFER_PROOF_MISSING",
        "mismatch": "STRATEGIC_RESPONSE_ARTIFACT_MODE_MISMATCH",
        "invalid": "STRATEGIC_RESPONSE_ARTIFACT_INVALID",
        "runtime-blocked": "STRATEGIC_RESPONSE_BLOCKED",
        "pass": None,
    }[expected_code]
    if expected_issue_code is None:
        assert issues == []
    else:
        assert len(issues) == 1
        assert issues[0].code == expected_issue_code


def test_selected_equilibrium_evidence_drives_multiplicity_review(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    experiment_state = _persist_bundle_with_child_modes(
        store,
        bundle_mode="exact_equilibrium",
        closure_mode="exact_equilibrium",
        post_value_mode="exact_equilibrium",
        selection_dependence="tie_break_sensitive",
    )
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "equilibrium_selection_dependence": "deterministic",
                    "decomposition_status": "exact",
                },
                "artifacts_index": experiment_state.artifacts_index,
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_selected_equilibrium_multiplicity",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_RESPONSE_MULTIPLICITY"


def test_post_value_metadata_macro_mode_blocks_persisted_exact_bundle(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    experiment_state = _persist_bundle_with_child_modes(
        store,
        bundle_mode="exact_equilibrium",
        closure_mode="exact_equilibrium",
        post_value_mode="exact_equilibrium",
        post_value_metadata={"mode": "macro_abstracted"},
    )
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "decomposition_status": "exact",
                },
                "artifacts_index": experiment_state.artifacts_index,
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_post_value_metadata_macro",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_GAME_TRANSFER_PROOF_MISSING"


@pytest.mark.parametrize(
    ("missing_selection",),
    [("finite",), ("mfg",)],
    ids=("finite-selection-unreadable", "mfg-certificate-unreadable"),
)
def test_selected_equilibrium_evidence_cannot_be_replaced_by_legacy_summary(
    tmp_path: Path,
    missing_selection: str,
) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    mfg_equilibrium_ref = None
    selection_missing = missing_selection == "finite"
    if missing_selection == "mfg":
        mfg_equilibrium_ref = MeanFieldEquilibriumCertificateRef.model_validate(
            _artifact_ref(
                "missing-mfg-certificate",
                kind="ir.mean_field_equilibrium_certificate",
            ).model_dump(mode="json")
        )
    experiment_state = _persist_bundle_with_child_modes(
        store,
        bundle_mode="exact_equilibrium",
        closure_mode="exact_equilibrium",
        post_value_mode="exact_equilibrium",
        selection_missing=selection_missing,
        mfg_equilibrium_ref=mfg_equilibrium_ref,
    )
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "equilibrium_selection_dependence": "deterministic",
                    "decomposition_status": "exact",
                },
                "artifacts_index": experiment_state.artifacts_index,
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id=f"run_strategic_missing_{missing_selection}_selection",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_RESPONSE_ARTIFACT_INVALID"


def test_persisted_mfg_certificate_drives_selection_review(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    mfg_certificate_ref = persist_mean_field_equilibrium_certificate(
        ensure_ir_artifact_store(store),
        MeanFieldEquilibriumCertificate(
            intervention_kind=MeanFieldInterventionKind.COEFFICIENT,
            intervention_spec_ref=_artifact_ref("mfg-intervention", kind="ir.intervention_spec"),
            mean_field_model_class=MeanFieldModelClass.FIRST_ORDER,
            well_posedness=MeanFieldWellPosednessSummary(
                scm_solvability_ref=_artifact_ref(
                    "mfg-scm-solvability", kind="ir.scm_solvability_certificate"
                ),
                monotonicity_type=MeanFieldMonotonicityType.LASRY_LIONS,
                regularity_scope="global",
                uniqueness_status=MeanFieldUniquenessStatus.LOCAL_STABLE_BRANCH,
            ),
            identification=MeanFieldIdentificationSummary(
                graph_semantics=MeanFieldGraphSemantics.D_SEPARATION,
                positivity_status=MeanFieldPositivityStatus.VERIFIED,
                selection_rule=MeanFieldSelectionRule.STABLE_BRANCH,
            ),
        ),
    )
    experiment_state = _persist_bundle_with_child_modes(
        store,
        bundle_mode="exact_equilibrium",
        closure_mode="exact_equilibrium",
        post_value_mode="exact_equilibrium",
        mfg_equilibrium_ref=mfg_certificate_ref,
    )
    ctx = PassContext(
        ir=None,
        state={
            "strategic_response": {
                "fallback_mode": "exact_equilibrium",
                "mfg_uniqueness_status": "unique",
                "mfg_selection_rule": "none",
                "decomposition_status": "exact",
            },
            "artifacts_index": experiment_state.artifacts_index,
            "_store": store,
        },
        registry_bundle=None,
        profile=ValidationProfile.mvp(),
        run_id="run_strategic_persisted_mfg_selection",
    )

    issues = StrategicResponsePass().validate(ctx)

    assert {issue.code for issue in issues} == {
        "HUMAN_REVIEW_REQUESTED",
        "STRATEGIC_MFG_NUMERICS_PROVENANCE_MISSING",
    }
    assert (
        ctx.state["human_review_request"]["items"][0]["kind"]
        == "strategic_response_mfg_equilibrium_selection"
    )


def test_strategic_response_pass_blocks_invalid_selected_bundle_instead_of_using_summary(
    tmp_path: Path,
) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    experiment_state = ExperimentState(
        run_id="run_strategic_invalid_bundle",
        artifacts_index={
            "strategic_response_bundle_ref": CoreArtifactRef.model_validate(
                _artifact_ref("wrong-kind", kind="ir.other_artifact").model_dump(mode="json")
            )
        },
    )
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "decomposition_status": "exact",
                },
                "artifacts_index": experiment_state.artifacts_index,
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_invalid_bundle",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_RESPONSE_ARTIFACT_INVALID"


def test_strategic_response_pass_preserves_exact_fallback_behavior() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "decomposition_status": "exact",
                }
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_exact_fallback",
        )
    )

    assert issues == []


def test_strategic_response_pass_blocks_when_decomposition_is_blocked() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "macro_abstracted",
                    "equilibrium_selection_dependence": "deterministic",
                    "multiplicity_note": None,
                    "decomposition_status": "blocked",
                    "decomposition_failure_code": "decomposition_cross_world_anchor_undefined",
                }
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_decomposition_blocked",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_DECOMPOSITION_BLOCKED"


def test_strategic_response_pass_warns_when_decomposition_is_bounded() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "equilibrium_selection_dependence": "tie_break_sensitive",
                    "multiplicity_note": "Two equilibria induce different strategic shifts.",
                    "decomposition_status": "bounded",
                }
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_decomposition_bounded",
        )
    )

    assert len(issues) == 2
    assert {issue.code for issue in issues} == {
        "STRATEGIC_DECOMPOSITION_BOUNDED",
        "STRATEGIC_RESPONSE_MULTIPLICITY",
    }


def test_strategic_response_pass_requests_human_review_for_multiplicity_in_strict_mode() -> None:
    ctx = PassContext(
        ir=None,
        state={
            "strategic_response": {
                "fallback_mode": "exact_equilibrium",
                "equilibrium_selection_dependence": "tie_break_sensitive",
                "multiplicity_note": "Two equilibria remain plausible.",
            }
        },
        registry_bundle=None,
        profile=ValidationProfile.strict(),
        run_id="run_strategic",
    )

    issues = StrategicResponsePass().validate(ctx)

    assert len(issues) == 1
    assert issues[0].code == "HUMAN_REVIEW_REQUESTED"
    assert (
        ctx.state["human_review_request"]["items"][0]["kind"] == "strategic_response_multiplicity"
    )


def test_strategic_response_pass_requests_human_review_for_mfg_selection() -> None:
    ctx = PassContext(
        ir=None,
        state={
            "strategic_response": {
                "fallback_mode": "exact_equilibrium",
                "equilibrium_selection_dependence": "deterministic",
                "multiplicity_note": None,
                "decomposition_status": "exact",
                "mfg_uniqueness_status": "local_stable_branch",
                "mfg_selection_rule": "stable_branch",
            }
        },
        registry_bundle=None,
        profile=ValidationProfile.mvp(),
        run_id="run_strategic_mfg",
    )

    issues = StrategicResponsePass().validate(ctx)

    assert len(issues) == 1
    assert issues[0].code == "HUMAN_REVIEW_REQUESTED"
    assert (
        ctx.state["human_review_request"]["items"][0]["kind"]
        == "strategic_response_mfg_equilibrium_selection"
    )


def test_strategic_response_pass_warns_when_mfg_numerics_provenance_is_missing() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "equilibrium_selection_dependence": "deterministic",
                    "multiplicity_note": None,
                    "decomposition_status": "exact",
                    "mfg_uniqueness_status": "unique",
                    "mfg_selection_rule": "none",
                    "mfg_has_numerics_provenance": False,
                    "mfg_has_solver_residual": False,
                    "mfg_has_mass_conservation": False,
                }
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_mfg_missing_provenance",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "STRATEGIC_MFG_NUMERICS_PROVENANCE_MISSING"


def test_strategic_response_pass_requests_human_review_for_uncertified_iterated_loop() -> None:
    ctx = PassContext(
        ir=None,
        state={
            "strategic_response": {
                "fallback_mode": "exact_equilibrium",
                "equilibrium_selection_dependence": "deterministic",
                "multiplicity_note": None,
                "performative_loop": {
                    "analysis_scope": "iterated_loop",
                    "proof_family": "stateful_lipschitz",
                    "stability_status": "uncertified",
                    "reason_code": "global_contraction_failed",
                    "recommended_action": "single_shot_only",
                    "human_summary": "Global contraction could not be certified for unattended retraining.",
                },
            }
        },
        registry_bundle=None,
        profile=ValidationProfile.mvp(),
        run_id="run_strategic",
    )

    issues = StrategicResponsePass().validate(ctx)

    assert len(issues) == 1
    assert issues[0].code == "HUMAN_REVIEW_REQUESTED"
    assert ctx.state["human_review_request"]["items"][0]["kind"] == "strategic_performative_loop"


def test_strategic_response_pass_blocks_certified_unstable_iterated_loop() -> None:
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "equilibrium_selection_dependence": "deterministic",
                    "performative_loop": {
                        "analysis_scope": "iterated_loop",
                        "proof_family": "stateful_lipschitz",
                        "stability_status": "certified_unstable",
                        "reason_code": "local_spectral_radius_gt_one",
                        "recommended_action": "block_auto_iteration",
                        "human_summary": "Closed-loop Jacobian exceeds unit spectral radius.",
                    },
                }
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic",
        )
    )

    assert len(issues) == 1
    assert issues[0].code == "PERFORMATIVE_LOOP_UNSTABLE"


@pytest.mark.parametrize(
    ("selected_loop_artifact", "expected_code"),
    [
        ("valid_unstable", "PERFORMATIVE_LOOP_UNSTABLE"),
        ("unreadable", "STRATEGIC_RESPONSE_ARTIFACT_INVALID"),
        ("absent_optional", None),
    ],
    ids=("genuine-unstable-proof", "selected-proof-unreadable", "optional-ref-absent"),
)
def test_selected_performative_shift_cannot_be_dropped_from_governance(
    tmp_path: Path,
    selected_loop_artifact: str,
    expected_code: str | None,
) -> None:
    store = FileSystemCAS(tmp_path / "artifacts")
    performative_shift_ref = None
    if selected_loop_artifact == "valid_unstable":
        performative_shift_ref = persist_performative_shift_summary(
            ensure_ir_artifact_store(store),
            PerformativeShiftSummary(
                analysis_scope="iterated_loop",
                proof_family="stateful_lipschitz",
                stability_status="certified_unstable",
                reason_code="local_spectral_radius_gt_one",
                recommended_action="block_auto_iteration",
                human_summary="Closed-loop Jacobian exceeds unit spectral radius.",
            ),
        )
    elif selected_loop_artifact == "unreadable":
        performative_shift_ref = _artifact_ref(
            "missing-performative-shift",
            kind="ir.performative_shift_summary",
        )

    experiment_state = _persist_bundle_with_child_modes(
        store,
        bundle_mode="exact_equilibrium",
        closure_mode="exact_equilibrium",
        post_value_mode="exact_equilibrium",
        performative_shift_ref=performative_shift_ref,
    )
    issues = StrategicResponsePass().validate(
        PassContext(
            ir=None,
            state={
                "strategic_response": {
                    "fallback_mode": "exact_equilibrium",
                    "decomposition_status": "exact",
                },
                "artifacts_index": experiment_state.artifacts_index,
                "_store": store,
            },
            registry_bundle=None,
            profile=ValidationProfile.mvp(),
            run_id="run_strategic_performative_shift_selected",
        )
    )

    if expected_code is None:
        assert issues == []
    else:
        assert len(issues) == 1
        assert issues[0].code == expected_code
