"""Exercise the native arbitration rule and the actual selected protected consumer."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions, SchemaInfo, ensure_ir_artifact_store
from polisyos.core.contracts import ProtectedPromotionScope, SelectedArtifactRef
from polisyos.core.contracts.foundry import Metrics
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.normative_arbitration import (
    ArbitrationOption,
    load_normative_arbitration_result,
    persist_normative_arbitration_result,
)
from polisyos.ir.artifacts import InputRef
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import (
    ConstraintSpec,
    NormativeArbitrationPolicy,
    NormativeFrame,
    ProblemFrame,
    StakeholderOutcomeBinding,
    StakeholderSpec,
    StakeholderUtilityTerm,
)
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.registry.refs import NormativeArbitrationResultRef
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore
from polisyos.runtime.quality.promotion_permit import (
    ProtectedPromotionRefusalError,
    RuntimeProtectedPromotion,
)
from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort
from polisyos.scientist.nodes.builtins.governance.run_normative_arbitration import (
    RunNormativeArbitrationNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_METRICS_REF,
    ARTIFACT_NORMATIVE_ARBITRATION_RESULT_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from tests._helpers.protected_promotion import appoint_sandbox_n9

if TYPE_CHECKING:
    from pathlib import Path

_POLICY = NormativeArbitrationPolicy.WEIGHTED_WELFARE
_SCOPE = ProtectedPromotionScope(
    tenant_id="local-study",
    cell_id="normative-authority",
    subject_id="service_decision",
    purpose="sandbox_internal_policy_status_promotion",
)
_REQUESTER = "spiffe://polisyos.test/conditional-decision"


def _produce(
    store: FileSystemCAS,
    root: Path,
    *,
    cost_weight: str | None,
    benefit_weight: Decimal = Decimal(1),
    split: bool = False,
    reverse: bool = False,
    skip_bound_binding: bool = False,
) -> SelectedArtifactRef:
    cost = StakeholderUtilityTerm(
        term_id="service_cost",
        stakeholder_id="constituency",
        binding_refs=["cost"],
        **({} if cost_weight is None else {"welfare_weight": Decimal(cost_weight)}),
    )
    benefit = [
        StakeholderUtilityTerm(
            term_id=f"service_{index}",
            stakeholder_id="constituency",
            binding_refs=["benefit"],
            coefficient=coefficient,
            welfare_weight=benefit_weight,
        )
        for index, coefficient in enumerate(
            [Decimal(".25"), Decimal(".75")] if split else [Decimal(1)]
        )
    ]
    terms = [
        *benefit,
        cost,
        StakeholderUtilityTerm(
            term_id="diagnostic",
            stakeholder_id="constituency",
            binding_refs=["trace"],
            coefficient=Decimal(0),
            welfare_weight=Decimal(1000),
        ),
    ]
    if reverse:
        terms.reverse()
    frame = ProblemFrame(
        problem_id=_SCOPE.subject_id,
        domain="custom",
        stakeholders=[StakeholderSpec(stakeholder_id="constituency", entity_type="agent")],
        hard_constraints=[
            ConstraintSpec(
                constraint_id="service_floor", slot_id="protected", operator=">=", value=5
            )
        ],
        normative_frame=NormativeFrame(
            default_policy=_POLICY,
            enabled_policies=[_POLICY],
            stakeholder_bindings=[
                StakeholderOutcomeBinding(
                    binding_id=key,
                    stakeholder_id="constituency",
                    channel="simulation_metric",
                    outcome_key=key,
                )
                for key in ("benefit", "cost", "trace")
            ],
            utility_terms=terms,
            hard_constraint_refs=[] if skip_bound_binding else ["service_floor"],
        ),
    )
    trinity_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(store),
        TrinityBundle(
            problem_frame=frame,
            policy_spec=PolicySpec(policy_id="service_policy"),
            model_spec=ModelSpec(
                model_id="service_model",
                data_snapshot_ref=f"sha256:{'0' * 64}",
                fidelity_level="hybrid",
            ),
        ),
    )
    metrics = Metrics(values={"benefit": 4, "cost": -500, "trace": 10_000, "protected": 6})
    metrics_ref = store.put_json(
        metrics.model_dump(mode="json"),
        PutOptions(
            kind=metrics.ARTIFACT_KIND,
            media_type=metrics.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=metrics.ARTIFACT_SCHEMA_NAME, version=metrics.ARTIFACT_SCHEMA_VERSION
            ),
        ),
        return_selected_profile=True,
    )
    registry = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store, registry, run_dir=root / "running")
    state = ExperimentState(
        run_id=run.run_manifest.run_id,
        inputs={INPUT_TRINITY_BUNDLE_REF: trinity_ref},
        artifacts_index={ARTIFACT_METRICS_REF: metrics_ref},
    )
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    outcome = RunNormativeArbitrationNode().execute(ctx, state)
    assert outcome.status == "ok"
    return SelectedArtifactRef.model_validate(
        outcome.state.artifacts_index[ARTIFACT_NORMATIVE_ARBITRATION_RESULT_REF].model_dump()
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("cost_weight", "split", "reverse"),
    [
        ("0", False, False),
        (None, False, False),
        (".01", False, False),
        ("0", True, False),
        (".01", True, True),
    ],
)
def test_term_weighting_drives_the_selected_protected_effect(
    tmp_path: Path,
    cost_weight: str | None,
    split: bool,
    reverse: bool,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    result_ref = _produce(store, tmp_path, cost_weight=cost_weight, split=split, reverse=reverse)
    fresh = FileSystemCAS(store.root)
    result = load_normative_arbitration_result(
        ensure_ir_artifact_store(fresh),
        NormativeArbitrationResultRef.model_validate(result_ref.model_dump()),
    )
    independent = Decimal(4) - Decimal(500) * Decimal(1 if cost_weight is None else cost_weight)
    assert result.policy_outcomes[0].metrics["weighted_delta"] == float(independent)
    assert result.per_stakeholder_utility[0].weighted_welfare_delta == float(independent)
    assert result.selected_option == (
        ArbitrationOption.PROPOSAL if independent > 0 else ArbitrationOption.BASELINE
    )

    db = tmp_path / "control.db"
    control = ControlPlaneStore(backend="sqlite", sqlite_path=db)
    unappointed = RuntimeProtectedPromotion(store=control, n9=CanonicalN9PromotionPort())
    assert (
        unappointed.prepare(
            scope=_SCOPE,
            requester_identity=_REQUESTER,
            attempt_id="read-first",
            candidate_ref=result_ref,
        )
        is None
    )
    appointed = appoint_sandbox_n9(
        store=control,
        artifact_store=fresh,
        scope=_SCOPE,
        candidate_ref=result_ref,
        requester_identity=_REQUESTER,
    )
    request = appointed.port.prepare(
        scope=_SCOPE,
        requester_identity=_REQUESTER,
        attempt_id="selected",
        candidate_ref=result_ref,
    )
    assert request is not None
    effect = appointed.port(request)
    assert effect.status == "committed", effect.reason
    assert effect.receipt is not None and effect.receipt.request.candidate_ref == result_ref
    reader = ControlPlaneStore(backend="sqlite", sqlite_path=db)
    assert reader.get_protected_promotion_receipt(request) == effect.receipt


@pytest.mark.integration
def test_issued_normative_permit_refused_after_durable_revocation(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    candidate = _produce(store, tmp_path, cost_weight="0")
    db = tmp_path / "control.db"
    control = ControlPlaneStore(backend="sqlite", sqlite_path=db)
    appointed = appoint_sandbox_n9(
        store=control,
        artifact_store=store,
        scope=_SCOPE,
        candidate_ref=candidate,
        requester_identity=_REQUESTER,
    )
    request = appointed.port.prepare(
        scope=_SCOPE,
        requester_identity=_REQUESTER,
        attempt_id="late",
        candidate_ref=candidate,
    )
    assert request is not None
    permit = appointed.issuer.issue_protected_promotion_permit(request, head=appointed.head)
    observer = ControlPlaneStore(backend="sqlite", sqlite_path=db)
    observer.revoke_protected_promotion_appointment(_SCOPE, expected_generation=1)
    with pytest.raises(ProtectedPromotionRefusalError, match="appointment_revoked"):
        control.commit_protected_promotion(request, permit=permit, source_store=store)
    assert observer.get_protected_promotion_receipt(request) is None
    head = observer.get_protected_promotion_head(_SCOPE)
    assert head is not None and head.revoked and head.current_effect_ref is None
    assert store.verify(candidate).ok


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["forged_choice", "unattached_floor", "all_weights_zero"])
def test_protected_consumer_recomputes_choice_and_floor(tmp_path: Path, failure: str) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    result_ref = _produce(
        store,
        tmp_path,
        cost_weight="0",
        skip_bound_binding=failure == "unattached_floor",
        benefit_weight=Decimal(0) if failure == "all_weights_zero" else Decimal(1),
    )
    ir = ensure_ir_artifact_store(store)
    result = load_normative_arbitration_result(
        ir, NormativeArbitrationResultRef.model_validate(result_ref.model_dump())
    )
    if failure == "all_weights_zero":
        assert result.selected_option == ArbitrationOption.INDETERMINATE
        assert result.policy_outcomes[0].metrics["weighted_delta"] == 0.0
    if failure == "forged_choice":
        manifest = store.get_manifest(result_ref)
        forged = result.model_copy(update={"selected_option": ArbitrationOption.BASELINE})
        result_ref = SelectedArtifactRef.model_validate(
            persist_normative_arbitration_result(
                ir,
                forged,
                inputs=[
                    InputRef.model_validate(item.model_dump(mode="json"))
                    for item in manifest.inputs
                ],
            ).model_dump()
        )
    db = tmp_path / "control.db"
    control = ControlPlaneStore(backend="sqlite", sqlite_path=db)
    appointed = appoint_sandbox_n9(
        store=control,
        artifact_store=store,
        scope=_SCOPE,
        candidate_ref=result_ref,
        requester_identity=_REQUESTER,
    )
    request = appointed.port.prepare(
        scope=_SCOPE,
        requester_identity=_REQUESTER,
        attempt_id="invalid",
        candidate_ref=result_ref,
    )
    assert request is not None
    outcome = appointed.port(request)
    assert outcome.status == "blocked"
    assert outcome.reason == "protected_promotion_normative_decision_unverified"
    assert (
        ControlPlaneStore(backend="sqlite", sqlite_path=db).get_protected_promotion_receipt(request)
        is None
    )
