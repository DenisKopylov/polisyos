from __future__ import annotations

from copy import deepcopy

import pytest

from polisyos.common.canonical_profile import CanonicalProfileRefusalError
from polisyos.core.artifacts import (
    ArtifactIntegrityError,
    CanonInfo,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
)
from polisyos.core.artifacts.canonical_profile import (
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    read_core_json_artifact_bounded,
)
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.canon.canon_json import CORE_TAG_POLICY_ID, CanonSpec
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    DiagnosticTest,
    EstimationStatus,
    persist_causal_effect_report,
)
from polisyos.runtime.http.services.artifact_inspector import (
    ArtifactInspectorService,
    ArtifactSurfaceAdmissionError,
)
from polisyos.runtime.http.services.lineage import LineageService


def _authority_boundary() -> dict[str, object]:
    return {
        "boundary_id": "boundary-inspector-test",
        "authoritative_for": ["runtime_closeout_authority"],
        "may_not_use_for": ["publication"],
        "source_authority": "inspector_test_fixture",
        "posture": "governed",
        "rule_version_refs": ["policyos.test.authority.v1"],
        "evidence_kind": "measurement",
        "decision_grade": "decision_admissible",
    }


def test_redaction_hook_failure_fails_closed(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = store.put_bytes(
        to_canonical_bytes(
            {
                "authority_boundary": _authority_boundary(),
                "value": "safe preview text",
            }
        ),
        PutOptions(kind="test.preview", media_type="application/json", canon=CanonInfo()),
    )
    service = ArtifactInspectorService(
        store=store,
        lineage_service=LineageService(store=store),
        redaction_hooks={
            "test.preview": lambda preview, mode: (_ for _ in ()).throw(RuntimeError("boom"))
        },
    )

    preview = service.get_content_preview(ref.artifact_id)

    assert preview.preview == "[REDACTED]"


def test_predictive_content_sidecar_requires_the_candidate_surface_opt_in(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = {
        "authority_boundary": _authority_boundary(),
        "schema_version": "1.0",
        "report_id": "predictive-content-opt-in",
        "metadata": {
            "estimand": "predictive_interval_coverage",
            "authority_scope": "predictive_only",
            "bridge_status": "bridge_pending",
        },
        "degraded_reasons": ["trust_screening:predictive_only_bridge_pending"],
        "degraded": True,
        "trust_eligible": False,
        "trust_score": None,
        "n_scenarios": 1,
        "scenarios": [
            {
                "scenario_id": "one-scenario",
                "requested_count": 1,
                "compared_count": 1,
                "missing_count": 0,
                "invalid_count": 0,
                "interval_requested_count": 1,
                "interval_available_count": 1,
                "interval_evaluated_count": 1,
                "interval_hit_count": 1,
                "interval_hit_rate": 1.0,
                "coverage_probability": 1.0,
                "nominal_confidence_level": 0.9,
                "interval_type": "prediction",
                "outcome_comparisons": [
                    {
                        "metric_name": "metric",
                        "y_true": 2.0,
                        "ci_lower": 1.0,
                        "ci_upper": 3.0,
                        "within_ci": True,
                    }
                ],
            }
        ],
    }
    ref = store.put_json(
        payload,
        PutOptions(
            kind="ir.backtest_report",
            media_type="application/json",
            schema=SchemaInfo(name="ir.backtest_report", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    service = ArtifactInspectorService(
        store=store,
        lineage_service=LineageService(store=store),
    )

    default_preview = service.get_content_preview(ref.artifact_id)
    opted_in_preview = service.get_content_preview(
        ref.artifact_id,
        allow_candidate_predictive_diagnostic_surface=True,
    )

    assert default_preview.predictive_coverage_diagnostic is None
    assert opted_in_preview.predictive_coverage_diagnostic is not None
    assert (
        opted_in_preview.predictive_coverage_diagnostic.source_materialization
        == "reader_materialized"
    )
    assert opted_in_preview.predictive_coverage_diagnostic.measurement_status == "not_measured"
    assert opted_in_preview.predictive_coverage_diagnostic.reason_code == "unsupported_report_scope"
    assert opted_in_preview.predictive_coverage_diagnostic.scenarios == []

    # Preserve the exact report bytes and put native evidence only in the
    # selected cohort edge. The bounded preview cannot verify that trajectory.
    native_ref = store.put_json(
        {"candidate": "native"},
        PutOptions(kind="scientist.backtest.native_forecast", media_type="application/json"),
        return_selected_profile=True,
    )
    cohort_ref = store.put_json(
        {"replica": 1},
        PutOptions(
            kind="scientist.backtest.replica_cohort",
            media_type="application/json",
            inputs=[input_ref_from_artifact_ref(native_ref, role="native_forecast:1")],
        ),
        return_selected_profile=True,
    )
    sibling = store.put_json(
        payload,
        PutOptions(
            kind="ir.backtest_report",
            media_type="application/json",
            schema=SchemaInfo(name="ir.backtest_report", version="1.0"),
            inputs=[input_ref_from_artifact_ref(cohort_ref, role="replica_cohort:one-scenario")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    assert sibling.artifact_id == ref.artifact_id
    sibling_manifest = store.get_manifest(sibling)
    diagnostic = service.get_predictive_coverage_diagnostic(
        sibling.artifact_id, manifest=sibling_manifest
    )
    assert diagnostic is not None
    assert diagnostic.measurement_status == "not_measured"
    assert diagnostic.reason_code == "unsupported_report_scope"
    assert diagnostic.scenarios == []
    raw_preview = service.get_content_preview(
        sibling.artifact_id,
        manifest=sibling_manifest,
        allow_candidate_predictive_diagnostic_surface=True,
    )
    assert raw_preview.preview == opted_in_preview.preview
    assert raw_preview.predictive_coverage_diagnostic == diagnostic

    legacy_cohort = store.put_json(
        {"replica": "legacy"},
        PutOptions(kind="scientist.backtest.replica_cohort", media_type="application/json"),
        return_selected_profile=True,
    )
    legacy_report = store.put_json(
        payload,
        PutOptions(
            kind="ir.backtest_report",
            media_type="application/json",
            schema=SchemaInfo(name="ir.backtest_report", version="1.0"),
            inputs=[input_ref_from_artifact_ref(legacy_cohort, role="replica_cohort:one-scenario")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    legacy_diagnostic = service.get_predictive_coverage_diagnostic(
        legacy_report.artifact_id, manifest=store.get_manifest(legacy_report)
    )
    assert legacy_diagnostic is not None
    assert legacy_diagnostic.measurement_status == "not_measured"
    assert legacy_diagnostic.reason_code == "unsupported_report_scope"

    # These are structurally valid synthetic interval payloads, not native
    # interval production. Retained native modes or reasons still prevent a
    # measurement even when native metadata and edges have been stripped.
    from copy import deepcopy

    for marker in ("scenario_mode", "report_mode", "reason", "replica_projection"):
        changed_payload = deepcopy(payload)
        if marker == "scenario_mode":
            changed_payload["prediction_mode_effective"] = "mixed"
            changed_payload["scenarios"][0]["metadata"] = {
                "prediction_source_effective": "scientist_candidate"
            }
        elif marker == "report_mode":
            changed_payload["prediction_mode_effective"] = "scientist_unavailable"
        elif marker == "reason":
            changed_payload["degraded_reasons"].append(
                "one-scenario: native_temporal_mapping_not_established"
            )
        else:
            changed_payload["scenarios"][0]["metadata"] = {"native_replica_projection": {}}
        changed_ref = store.put_json(
            changed_payload,
            PutOptions(
                kind="ir.backtest_report",
                media_type="application/json",
                schema=SchemaInfo(name="ir.backtest_report", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        changed_diagnostic = service.get_predictive_coverage_diagnostic(
            changed_ref.artifact_id, manifest=store.get_manifest(changed_ref)
        )
        assert changed_diagnostic is not None
        assert changed_diagnostic.measurement_status == "not_measured"
        assert changed_diagnostic.reason_code == "unsupported_report_scope"


def test_decision_packet_preview_adds_typed_sidecar(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    quote = "Le relevé couvre vingt dossiers."
    quote_ref = store.put_bytes(
        quote.encode(),
        PutOptions(kind="tests.quote_fragment", media_type="text/plain"),
    )
    source = {"ref": str(quote_ref.artifact_id), "kind": "source", "language": "fr"}
    payload = {
        "authority_boundary": _authority_boundary(),
        "evidence_summary_blocks": [
            {"content": quote, "author": "citation", "sources": [source]},
            {
                "content": quote,
                "author": "citation",
                "sources": [source, {**source, "language": "en"}],
            },
            {"content": quote, "author": "human", "sources": [source]},
        ],
        "document_outline": [
            {
                "section_id": "policy_answer",
                "section_type": "policy",
                "title": "Recommendation",
            }
        ],
        "metric_significance_by_metric": {
            "gdp_change": {
                "effect_size": 0.23,
                "p_value": 0.02,
                "test_id": "paired_t",
                "test_label": "Paired t test",
            }
        },
        "metric_validation_comparison_rows": [
            {
                "metric_id": "gdp_change",
                "effect_size": 0.23,
                "ci_low": 0.12,
                "ci_high": 0.34,
                "resampling_method": "analytic",
                "test_id": "paired_t",
            }
        ],
    }
    spec = CanonSpec(forbid_floats=False)
    ref = store.put_bytes(
        to_canonical_bytes(payload, spec),
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            canon=CanonInfo(forbid_floats=False),
        ),
    )
    service = ArtifactInspectorService(
        store=store,
        lineage_service=LineageService(store=store),
    )

    preview = service.get_content_preview(ref.artifact_id)

    assert preview.decision_packet_preview is not None
    quotations = preview.decision_packet_preview.evidence_summary_blocks
    assert quotations[0].content == store.get_bytes(quote_ref).decode()
    assert quotations[0].sources == [source]
    assert all("language" not in item for block in quotations[1:] for item in block.sources)
    assert preview.decision_packet_preview.causal_projection_status == "absent"
    assert preview.decision_packet_preview.causal is None
    assert preview.decision_packet_preview.document_outline[0].section_type == "policy"
    structured_effect = preview.decision_packet_preview.metric_significance_by_metric[
        "gdp_change"
    ].effect_size
    assert structured_effect is not None
    assert structured_effect.point == 0.23
    assert structured_effect.ci_95 == (0.12, 0.34)
    assert structured_effect.method == "analytic"


def test_decision_packet_preview_scopes_legacy_macro_strategy_without_mutating_raw(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    strategy = {
        "closure_summary": {
            "mode": "macro_abstracted",
            "abstraction_transfer_scope": "policy_value",
        },
        "abstraction_transfer_scope": "equilibrium",
        "selected_equilibrium": {"agency": "increase_support"},
        "performative_loop": {"recommended_action": "allow_auto_iteration"},
        "post_adaptation_policy_value": 12.5,
        "micro_positive_evidence": [
            {"effect": "positive", "variable": "employment"},
            {"effect": "positive", "variable": "retention"},
        ],
    }
    payload = {
        "authority_boundary": _authority_boundary(),
        "strategic": strategy,
    }
    original_payload = deepcopy(payload)
    ref = store.put_bytes(
        to_canonical_bytes(payload, CanonSpec(forbid_floats=False)),
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            canon=CanonInfo(forbid_floats=False),
        ),
    )
    service = ArtifactInspectorService(
        store=store,
        lineage_service=LineageService(store=store),
    )

    preview = service.get_content_preview(ref.artifact_id)

    sidecar = preview.decision_packet_preview
    assert sidecar is not None
    assert preview.preview == original_payload
    assert payload == original_payload
    projected = sidecar.model_dump(mode="json")["strategic"]
    assert projected["fallback_mode"] == "macro_abstracted"
    assert projected["abstraction_transfer_status"] == "not_established"
    assert "abstraction_transfer_scope" not in projected
    assert projected["abstraction_target_transfer_scope"] == "equilibrium"
    assert "selected_equilibrium" not in projected
    assert "performative_loop" not in projected
    assert "post_adaptation_policy_value" not in projected
    assert projected["micro_positive_evidence"] == strategy["micro_positive_evidence"]

    closure = projected["closure_summary"]
    assert closure["mode"] == "macro_abstracted"
    assert closure["abstraction_transfer_status"] == "not_established"
    assert "abstraction_transfer_scope" not in closure
    assert closure["abstraction_target_transfer_scope"] == "policy_value"

    diagnostic = projected["macro_game_diagnostic"]
    assert diagnostic["scope"] == "macro_game_only"
    assert diagnostic["selected_equilibrium"] == strategy["selected_equilibrium"]
    assert diagnostic["performative_loop"]["recommended_action"] == "allow_auto_iteration"
    assert diagnostic["post_adaptation_policy_value"] == 12.5


@pytest.mark.parametrize("mutation", ["unknown_number", "false_causal_authority", "foreign_report"])
@pytest.mark.parametrize("selected_profile", [True, False], ids=["selected", "legacy_default"])
def test_decision_packet_causal_preview_binds_the_selected_report(
    tmp_path, mutation: str, selected_profile: bool
) -> None:
    store = FileSystemCAS(tmp_path)
    missing = mutation == "unknown_number"
    report = CausalEffectReport(
        method=CausalMethod.DIFFERENCE_IN_DIFFERENCES,
        status=EstimationStatus.INPUT_INVALID if missing else EstimationStatus.SUCCESS,
        status_reason="no control group" if missing else None,
        estimand="ATT",
        point_estimate=None if missing else 0.0,
        confidence_interval=None if missing else (-0.5, 0.5),
        confidence_level=None if missing else 0.95,
        inference_method="none" if missing else "asymptotic",
        diagnostics=[]
        if missing
        else [
            DiagnosticTest(
                test_name="pre_trend_parallelism",
                statistic=0.0,
                p_value=1.0,
                passed=True,
                details={
                    "identification_authority": False,
                    "limitation": "Non-rejection cannot establish untreated potential-outcome parallel trends.",
                },
            )
        ],
        sample_size=96,
        n_treated=12 if missing else 6,
        n_control=0 if missing else 6,
        pre_periods=4,
        post_periods=4,
    )
    ref = persist_causal_effect_report(
        ensure_ir_artifact_store(store), report, return_selected_profile=selected_profile
    )
    source = str(ref.artifact_id)
    fields = {
        "method",
        "status",
        "status_reason",
        "estimand",
        "point_estimate",
        "confidence_interval",
        "inference_method",
        "diagnostics",
        "p_value",
        "placebo_p_value",
    }
    causal = {**report.model_dump(mode="json", include=fields), "report_ref": source}
    changed = deepcopy(causal)
    if mutation == "unknown_number":
        changed["point_estimate"] = 0.0
    elif mutation == "false_causal_authority":
        changed["diagnostics"][0]["details"]["identification_authority"] = True
    else:
        foreign = persist_causal_effect_report(
            ensure_ir_artifact_store(store),
            report.model_copy(update={"metadata": {"other_result": True}}),
            return_selected_profile=True,
        )
        changed["report_ref"] = str(foreign.artifact_id)

    def put_packet(section):
        return store.put_json(
            {
                "authority_boundary": _authority_boundary(),
                "artifacts": {"causal_report_ref": source},
                "causal": section,
            },
            PutOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
                inputs=[input_ref_from_artifact_ref(ref, role="artifact.causal_report_ref")],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    baseline_ref, changed_ref = put_packet(causal), put_packet(changed)
    reader = FileSystemCAS(tmp_path)
    service = ArtifactInspectorService(store=reader, lineage_service=LineageService(store=reader))

    exact_profile = artifact_manifest_profile_sha256(reader.get_manifest(ref))

    def can_read(link):
        return str(link.artifact_id) == source and link.manifest_profile_sha256 in (
            None,
            exact_profile,
        )

    baseline = service.get_content_preview(
        baseline_ref.artifact_id,
        manifest=reader.get_manifest(baseline_ref),
        can_read_causal_report=can_read,
    )
    disputed = service.get_content_preview(
        changed_ref.artifact_id,
        manifest=reader.get_manifest(changed_ref),
        can_read_causal_report=can_read,
    )

    assert baseline.decision_packet_preview is not None
    assert baseline.decision_packet_preview.model_dump(mode="json")["causal"] == causal
    assert baseline.decision_packet_preview.causal_projection_status == (
        "reconciled" if selected_profile else "legacy_default"
    )
    assert disputed.preview["causal"] == changed
    assert disputed.decision_packet_preview is not None
    assert disputed.decision_packet_preview.model_dump(mode="json")["causal"] is None
    assert disputed.decision_packet_preview.causal_projection_status == "not_established"

    for callback in (None, lambda _link: False, lambda link: link.manifest_profile_sha256 is None):
        denied = service.get_content_preview(
            baseline_ref.artifact_id,
            manifest=reader.get_manifest(baseline_ref),
            can_read_causal_report=callback,
        )
        assert denied.preview["causal"] == causal
        assert denied.decision_packet_preview is not None
        assert denied.decision_packet_preview.causal is None
        assert denied.decision_packet_preview.causal_projection_status == "not_established"


@pytest.mark.parametrize("measurement_profile", ["legacy", "valid", "wrong_fqn", "invalid_panel"])
def test_candidate_causal_preview_requires_exact_selected_method_inputs(
    tmp_path, measurement_profile
) -> None:
    from decimal import Decimal

    from polisyos.core.contracts import VariableRepresentation
    from polisyos.foundry.methods.causal import PanelObservationalData
    from polisyos.ir.observation.bundles import (
        OBSERVATION_METHOD_INPUT_SCHEMA_NAME,
        OBSERVATION_METHOD_INPUT_SCHEMA_VERSION,
        ObservationMethodInputEnvelope,
    )
    from tests._helpers.artifacts import (
        make_variable_semantic_definition,
        put_selected_variable_contract,
    )

    store = FileSystemCAS(tmp_path)
    report = CausalEffectReport(
        method=CausalMethod.DIFFERENCE_IN_DIFFERENCES,
        estimand="ATT",
        point_estimate=3.0,
        confidence_interval=(2.0, 4.0),
        confidence_level=0.8,
        inference_method="asymptotic",
        sample_size=12,
        n_treated=2,
        n_control=2,
        pre_periods=1,
        post_periods=2,
        method_params={
            "null_statistic": "centered_studentized_scalar",
            "null_effect": -1000.0,
            "null_rejected": False,
        }
        if measurement_profile != "legacy"
        else {},
    )
    panel = {
        "outcome": [[1, 4, 5], [2, 5, 6], [1, 1, 2], [2, 2, 3]],
        "treatment": [1, 1, 0, 0],
        "time_treatment": 1,
    }
    if measurement_profile != "legacy":
        definition, _ = make_variable_semantic_definition(store, "fixture.synthetic_mass")
        representation = put_selected_variable_contract(
            store,
            VariableRepresentation(
                representation_id="fixture.grams",
                revision="1",
                semantic_definition_ref=definition,
                quantity_kind="outcome",
                measure_form="absolute",
                unit_id="g",
                scale_to_unit=Decimal("0.001"),
            ),
            inputs=[input_ref_from_artifact_ref(definition, role="semantic_definition")],
        )
        panel_fqn = f"{PanelObservationalData.__module__}.{PanelObservationalData.__name__}"
        if measurement_profile == "wrong_fqn":
            panel_fqn = f"{PanelObservationalData.__module__}.RDDObservationalData"
        if measurement_profile == "invalid_panel":
            panel["treatment"] = [1, 0]
        data = ObservationMethodInputEnvelope(
            contract_target={
                "contract_id": PanelObservationalData.contract_id,
                "contract_fqn": panel_fqn,
            },
            contract_payload=panel,
        ).model_dump(mode="json")
        data_options = PutOptions(
            kind="ir.observation_method_input",
            media_type="application/json",
            schema=SchemaInfo(
                name=OBSERVATION_METHOD_INPUT_SCHEMA_NAME,
                version=OBSERVATION_METHOD_INPUT_SCHEMA_VERSION,
            ),
            inputs=[input_ref_from_artifact_ref(representation, role="outcome_representation")],
        )
    else:
        representation = None
        data = panel
        data_options = PutOptions(kind="ir.observational_data", media_type="application/json")
    source = store.put_json(data, data_options, return_selected_profile=True)
    method_output = store.put_json(
        {"report": report.model_dump(mode="json")},
        PutOptions(
            kind="scientist.method_result.causal.inference.did",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.MethodResult", version="0.1.0"),
            inputs=[input_ref_from_artifact_ref(source, role="input:causal_observational_data")],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    selected_report = persist_causal_effect_report(
        ensure_ir_artifact_store(store),
        report,
        inputs=[input_ref_from_artifact_ref(method_output, role="causal_method_result")],
        return_selected_profile=True,
    )
    report_edge = input_ref_from_artifact_ref(selected_report, role="artifact.causal_report_ref")
    section = report.model_dump(
        mode="json",
        include={
            "method",
            "status",
            "status_reason",
            "estimand",
            "point_estimate",
            "confidence_interval",
            "inference_method",
            "diagnostics",
            "p_value",
            "placebo_p_value",
        },
    )
    section["report_ref"] = str(selected_report.artifact_id)
    payload = {"causal": section, "policy_answer": {"executive_summary": "Internal summary"}}
    options = PutOptions(
        kind="scientist.decision_packet",
        media_type="application/json",
        inputs=[report_edge],
    )
    packet = store.put_json(
        payload,
        options,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    explicitly_governed = store.put_json(
        {**payload, "authority_boundary": _authority_boundary()},
        options,
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    reader = FileSystemCAS(store.root)
    if measurement_profile in ("wrong_fqn", "invalid_panel"):
        from polisyos.runtime.http.services.artifact_inspector import (
            _decision_packet_causal_projection,
        )

        status, causal = _decision_packet_causal_projection(
            reader,
            reader.get_manifest(packet),
            payload,
            can_read_source=lambda _link: True,
            require_selected_method_result=True,
        )
        assert status == "reconciled" and causal is not None
        assert causal["point_estimate"] == 3.0
        assert causal["confidence_interval"] == [2.0, 4.0]
        assert causal["observational_source_ref"] == source.model_dump(mode="json")
        assert causal["measurement_status"] == "not_established"
        assert causal["outcome_representation"] is None
        return
    service = ArtifactInspectorService(store=reader, lineage_service=LineageService(store=reader))
    with pytest.raises(ArtifactSurfaceAdmissionError):
        service.get_content_preview(packet.artifact_id, manifest=reader.get_manifest(packet))
    with pytest.raises(ArtifactSurfaceAdmissionError):
        service.get_content_preview(
            explicitly_governed.artifact_id,
            manifest=reader.get_manifest(explicitly_governed),
            can_read_causal_report=lambda _link: True,
            candidate_causal_preview=True,
        )
    read_profiles = {
        (str(item.artifact_id), item.manifest_profile_sha256) for item in (source, method_output)
    }
    read_profiles.add((str(report_edge.artifact_id), report_edge.manifest_profile_sha256))
    required_nested_profiles = (
        source.manifest_profile_sha256,
        method_output.manifest_profile_sha256,
    )
    unavailable_links = (None, report_edge.manifest_profile_sha256, *required_nested_profiles)
    if representation is not None:
        read_profiles.update(
            (str(item.artifact_id), item.manifest_profile_sha256)
            for item in (representation, definition)
        )
        unavailable_links += (
            representation.manifest_profile_sha256,
            definition.manifest_profile_sha256,
        )
    for unavailable in unavailable_links:

        def can_access(link, withheld=unavailable):
            return (
                str(link.artifact_id),
                link.manifest_profile_sha256,
            ) in read_profiles and link.manifest_profile_sha256 != withheld

        preview = service.get_content_preview(
            packet.artifact_id,
            manifest=reader.get_manifest(packet),
            can_read_causal_report=can_access,
            candidate_causal_preview=True,
        )
        assert preview.preview is None and preview.decision_packet_preview is not None
        sidecar = preview.decision_packet_preview
        if unavailable in (report_edge.manifest_profile_sha256, *required_nested_profiles):
            assert sidecar.causal_projection_status == "not_established"
            assert sidecar.causal is None
            continue
        assert sidecar.causal_projection_status == "reconciled"
        assert sidecar.causal is not None
        assert sidecar.causal["point_estimate"] == 3.0
        assert sidecar.causal["confidence_interval"] == [2.0, 4.0]
        assert sidecar.causal["confidence_level"] == 0.8
        assert sidecar.causal["observational_source_ref"] == source.model_dump(mode="json")
        assert sidecar.causal["method_result_ref"] == method_output.model_dump(mode="json")
        assert "policy_answer" not in sidecar.model_dump()
        measurement = sidecar.causal["outcome_representation"]
        if measurement_profile == "valid" and unavailable is None:
            assert representation is not None
            assert sidecar.causal["measurement_status"] == "source_declared"
            assert measurement["representation_ref"] == representation.model_dump(mode="json")
            assert measurement["unit_id"] == "g"
            assert measurement["scale_to_unit"] == "0.001"
            assert measurement["null_effect"] == -1000.0
            assert measurement["null_rejected"] is False
        else:
            assert sidecar.causal["measurement_status"] == "not_established"
            assert measurement is None


def test_bounded_json_inspection_refuses_before_reading_over_cap_bytes(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = to_canonical_bytes({"large": "x" * 1_200})
    ref = store.put_bytes(
        payload,
        PutOptions(
            kind="test.bounded_preview",
            media_type="application/json",
            schema=SchemaInfo(name="test.bounded_preview", version="1"),
            canon=CanonInfo(),
        ),
        return_selected_profile=True,
    )
    manifest = store.get_manifest_by_profile(ref.artifact_id, ref.manifest_profile_sha256)

    class ReadSpy:
        def __init__(self, target):
            self.target = target
            self.bounded_opens = 0
            self.get_bytes_calls = 0

        def __getattr__(self, name):
            return getattr(self.target, name)

        def open_member_bounded(self, *args, **kwargs):
            self.bounded_opens += 1
            return self.target.open_member_bounded(*args, **kwargs)

        def get_bytes(self, selector):
            self.get_bytes_calls += 1
            return self.target.get_bytes(selector)

    observed_store = ReadSpy(store)
    service = ArtifactInspectorService(
        store=observed_store,
        lineage_service=LineageService(store=store),
        default_max_preview_bytes=1024,
    )

    try:
        service.get_content_preview(ref.artifact_id, max_bytes=1024, manifest=manifest)
    except CoreJsonReadBoundsRefusalError as exc:
        refusal = exc
    else:
        raise AssertionError("over-limit JSON was materialized")

    assert refusal.code == "canon_profile_bounded_bytes_exceeded"
    assert refusal.limit_name == "max_bytes"
    assert refusal.observed_payload_bytes == 0
    assert refusal.observed_payload_size == len(payload)
    assert refusal.payload_integrity_verified is False
    assert observed_store.bounded_opens == 1
    assert observed_store.get_bytes_calls == 0


def test_non_json_preview_uses_bounded_full_read_and_preserves_gate_payload(
    tmp_path, monkeypatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = bytes(range(256)) * 1024
    ref = store.put_bytes(
        payload,
        PutOptions(kind="test.bounded_binary_preview", media_type="application/octet-stream"),
        return_selected_profile=True,
    )

    class ReadSpy:
        def __init__(self, target):
            self.target = target
            self.bounded_opens = 0
            self.get_bytes_calls = 0
            self.attempt = None

        def __getattr__(self, name):
            return getattr(self.target, name)

        def open_member_bounded(self, *args, **kwargs):
            self.bounded_opens += 1
            self.attempt = self.target.open_member_bounded(*args, **kwargs)
            return self.attempt

        def get_bytes(self, selector):
            self.get_bytes_calls += 1
            return self.target.get_bytes(selector)

    observed_store = ReadSpy(store)
    service = ArtifactInspectorService(
        store=observed_store,
        lineage_service=LineageService(store=store),
        default_max_preview_bytes=1024,
    )
    admitted_payloads = []
    monkeypatch.setattr(
        service,
        "_assert_surface_admission_allowed",
        lambda payload, **kwargs: admitted_payloads.append(payload),
    )

    preview = service.get_content_preview(
        ref.artifact_id, max_bytes=1024, manifest=store.get_manifest(ref)
    )

    assert preview.mode == "binary"
    assert preview.preview == payload[:1024].hex()
    assert preview.size_bytes == len(payload)
    assert preview.truncated is True
    assert admitted_payloads == [payload]
    assert observed_store.bounded_opens == 1
    assert observed_store.get_bytes_calls == 0
    assert observed_store.attempt.usage.observed_payload_bytes == len(payload)
    assert observed_store.attempt.usage.payload_integrity_verified is True


def test_non_json_preview_refuses_corrupt_final_chunk_without_get_bytes(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = bytes(range(256)) * 513
    ref = store.put_bytes(
        payload,
        PutOptions(kind="test.bounded_binary_preview", media_type="application/octet-stream"),
        return_selected_profile=True,
    )

    class TailCorruptingReadSpy:
        def __init__(self, target):
            self.target = target
            self.bounded_opens = 0
            self.get_bytes_calls = 0
            self.attempt = None

        def __getattr__(self, name):
            return getattr(self.target, name)

        def open_member_bounded(self, selected_ref, *args, **kwargs):
            self.bounded_opens += 1
            member_path = self.target._member_path(
                selected_ref.artifact_id,
                "blob",
                selected_ref.manifest_profile_sha256,
            )
            corrupt = bytearray(member_path.read_bytes())
            corrupt[-1] ^= 1
            member_path.write_bytes(corrupt)
            self.attempt = self.target.open_member_bounded(selected_ref, *args, **kwargs)
            return self.attempt

        def get_bytes(self, selector):
            self.get_bytes_calls += 1
            return self.target.get_bytes(selector)

    observed_store = TailCorruptingReadSpy(store)
    service = ArtifactInspectorService(
        store=observed_store,
        lineage_service=LineageService(store=store),
        default_max_preview_bytes=1024,
    )

    with pytest.raises(ArtifactIntegrityError):
        service.get_content_preview(
            ref.artifact_id, max_bytes=1024, manifest=store.get_manifest(ref)
        )

    assert observed_store.bounded_opens == 1
    assert observed_store.get_bytes_calls == 0
    assert observed_store.attempt.usage.observed_payload_bytes == len(payload)
    assert observed_store.attempt.usage.payload_integrity_verified is False


def test_non_json_preview_refuses_over_admission_limit_before_payload_open(
    tmp_path, monkeypatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = b"x" * 2048
    ref = store.put_bytes(
        payload,
        PutOptions(kind="test.bounded_binary_preview", media_type="application/octet-stream"),
        return_selected_profile=True,
    )

    class ReadSpy:
        def __init__(self, target):
            self.target = target
            self.bounded_opens = 0
            self.get_bytes_calls = 0

        def __getattr__(self, name):
            return getattr(self.target, name)

        def open_member_bounded(self, *args, **kwargs):
            self.bounded_opens += 1
            return self.target.open_member_bounded(*args, **kwargs)

        def get_bytes(self, selector):
            self.get_bytes_calls += 1
            return self.target.get_bytes(selector)

    observed_store = ReadSpy(store)
    service = ArtifactInspectorService(
        store=observed_store,
        lineage_service=LineageService(store=store),
        default_max_preview_bytes=1024,
    )
    monkeypatch.setattr(
        "polisyos.runtime.http.services.artifact_inspector.raw_semantic_limit",
        lambda: 1024,
    )

    with pytest.raises(CanonicalProfileRefusalError, match="raw_admission_limit_exceeded"):
        service.get_content_preview(
            ref.artifact_id, max_bytes=1024, manifest=store.get_manifest(ref)
        )

    assert observed_store.bounded_opens == 0
    assert observed_store.get_bytes_calls == 0


def test_small_json_inspection_records_core_policy_and_uses_bounded_owner(
    tmp_path,
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = {
        "authority_boundary": _authority_boundary(),
        "value": "selected",
    }
    ref = store.put_bytes(
        to_canonical_bytes(payload),
        PutOptions(
            kind="test.bounded_preview",
            media_type="application/json",
            schema=SchemaInfo(name="test.bounded_preview", version="1"),
            canon=CanonInfo(),
        ),
        return_selected_profile=True,
    )
    service = ArtifactInspectorService(
        store=store,
        lineage_service=LineageService(store=store),
        default_max_preview_bytes=1024,
    )

    preview = service.get_content_preview(ref.artifact_id)

    assert preview.mode == "json"
    assert preview.preview == payload
    assert preview.canon_read_status == "declared_bytes_conformant"
    bounded = read_core_json_artifact_bounded(
        store,
        ref,
        limits=CoreJsonReadLimits(
            max_bytes=1024,
            max_depth=128,
            max_elements=100_000,
            max_manifest_bytes=1_000_000,
        ),
    )
    assert bounded.profile_read.reader_policy_id == CORE_TAG_POLICY_ID
    assert ref.manifest_profile_sha256 is not None


def _actual_hte_wire_fixture(name: str) -> dict[str, object]:
    import json
    from pathlib import Path

    overlay_root = Path(__file__).resolve().parents[4]
    fixture = (
        overlay_root / "apps/runtime-dashboard/src/test/fixtures/decisionPacketHte-wire" / name
    )
    return json.loads(fixture.read_text())


def _decision_packet_preview_with_hte(tmp_path, hte: object):
    store = FileSystemCAS(tmp_path / "cas")
    payload = {"authority_boundary": _authority_boundary(), "hte": hte}
    ref = store.put_bytes(
        to_canonical_bytes(payload, CanonSpec(forbid_floats=False)),
        PutOptions(
            kind="scientist.decision_packet",
            media_type="application/json",
            canon=CanonInfo(forbid_floats=False),
        ),
    )
    service = ArtifactInspectorService(
        store=store,
        lineage_service=LineageService(store=store),
    )
    return service.get_content_preview(ref.artifact_id)


def test_decision_packet_hte_null_is_explicitly_absent(tmp_path) -> None:
    preview = _decision_packet_preview_with_hte(tmp_path, None)

    sidecar = preview.decision_packet_preview
    assert sidecar is not None
    assert sidecar.hte_projection_status == "absent"
    assert sidecar.hte is None
    assert sidecar.hte_legacy_limited is None


def test_decision_packet_hte_parses_actual_runtime_json_dto_with_tuple_fields(
    tmp_path,
) -> None:
    summary = _actual_hte_wire_fixture("runtime-r5-point-owner-builder.json")

    preview = _decision_packet_preview_with_hte(tmp_path, summary)

    sidecar = preview.decision_packet_preview
    assert sidecar is not None
    assert sidecar.hte_projection_status == "typed"
    assert sidecar.hte is not None
    assert sidecar.hte.kind == "point_estimate"
    assert sidecar.hte.hte_result_ref is None
    assert sidecar.hte.point_result_ref is not None


def test_decision_packet_hte_legacy_builder_wire_is_limited_and_unlinked(
    tmp_path,
) -> None:
    legacy = _actual_hte_wire_fixture("legacy-builder-wire.json")

    preview = _decision_packet_preview_with_hte(tmp_path, legacy)

    sidecar = preview.decision_packet_preview
    assert sidecar is not None
    assert sidecar.hte_projection_status == "legacy_limited"
    assert sidecar.hte is None
    limited = sidecar.hte_legacy_limited
    assert limited is not None
    assert limited.kind == "legacy_limited"
    assert limited.availability == "available"
    assert limited.source_result_ref == legacy["result_ref"]
    assert limited.ate == legacy["ate"]
    assert limited.bounds_meaning_status == "not_established"
    assert limited.conditional_coverage_status == "not_established"
    assert limited.population_coverage_status == "not_established"
    assert limited.authority_status == "limited_display_only"


def test_decision_packet_hte_parse_failure_has_no_legacy_numbers(tmp_path) -> None:
    legacy = {
        "result_ref": "sha256:" + "d" * 64,
        "parse_warning": "hte_result_parse_failed",
    }

    preview = _decision_packet_preview_with_hte(tmp_path, legacy)

    sidecar = preview.decision_packet_preview
    assert sidecar is not None
    assert sidecar.hte_projection_status == "legacy_limited"
    assert sidecar.hte is None
    limited = sidecar.hte_legacy_limited
    assert limited is not None
    assert limited.availability == "unavailable"
    assert limited.ate is None
    assert limited.ate_ci_lower is None
    assert limited.ate_ci_upper is None
    assert limited.top_features == []
    assert limited.warnings == []
    assert limited.parse_warning == "hte_result_parse_failed"


def test_decision_packet_hte_malformed_modern_never_falls_back_to_legacy(
    tmp_path,
) -> None:
    legacy = _actual_hte_wire_fixture("legacy-builder-wire.json")
    mixed = {
        **legacy,
        "kind": "point_estimate",
        "schema_version": "1.0",
    }

    preview = _decision_packet_preview_with_hte(tmp_path, mixed)

    sidecar = preview.decision_packet_preview
    assert sidecar is not None
    assert sidecar.hte_projection_status == "invalid"
    assert sidecar.hte is None
    assert sidecar.hte_legacy_limited is None
