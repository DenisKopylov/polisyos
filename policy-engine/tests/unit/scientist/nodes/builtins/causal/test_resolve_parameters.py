"""Gap-coverage tests for ResolveParametersNode."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import duckdb
import pytest

from polisyos.core.artifacts import (
    ensure_ir_artifact_store as _ensure_ir_artifact_store,
)
from polisyos.core.artifacts import (
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    InputRef,
    ProducerInfo,
)
from polisyos.core.artifacts.manifest import (
    SchemaInfo as CoreSchemaInfo,
)
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.data_forge.read_api.academic import (
    RetainedSKGSnapshotError,
    RetainedSKGSourceBinding,
    SKGQuery,
    retained_skg_source_binding,
)
from polisyos.foundry.methods.catalog.causal.parameter_transfer import ParameterTransfer
from polisyos.foundry.methods.catalog.causal.protocols import ParameterTransferData
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    GraphType,
    persist_causal_graph_model,
)
from polisyos.ir.analytics.context import ContextProfile
from polisyos.ir.analytics.cross_graph import (
    CrossGraphEvidenceProfile,
    CrossGraphEvidenceSummary,
    persist_cross_graph_evidence_profile,
)
from polisyos.ir.analytics.literature import EvidenceParameter
from polisyos.ir.analytics.parameters import (
    ContextAdaptiveParameterBundle,
    ContextAdaptiveParameterBundleV11,
    ContextAdaptiveParameterBundleV12,
    ParameterApplicability,
    load_context_adaptive_parameter_bundle,
    persist_context_adaptive_parameter_bundle,
    persist_context_adaptive_parameter_bundle_v1_1,
    persist_context_adaptive_parameter_bundle_v1_2,
)
from polisyos.ir.analytics.transportability import TransportabilityStatus, TransportMode
from polisyos.ir.artifacts import InputRef as IRInputRef
from polisyos.ir.artifacts import put_json_artifact
from polisyos.ir.model_layer.canon import CanonSpec
from polisyos.ir.registry.refs import (
    CausalGraphModelRef,
    ContextAdaptiveParameterBundleRef,
    CrossGraphEvidenceProfileRef,
)
from polisyos.runtime.http.resilience import guard_runtime_cas
from polisyos.scientist.nodes.builtins import errors as node_errors
from polisyos.scientist.nodes.builtins.causal.resolve_parameters import (
    ResolveParametersNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF,
    ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF,
    ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF,
)
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome
from polisyos.scientist.orchestration.engine.skg_snapshot import (
    SNAPSHOT_INPUT_KEY,
    retain_prepared_skg_read,
    retained_skg_snapshot_directory,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)


def _core_artifact_ref(
    ref: ArtifactRef
    | CausalGraphModelRef
    | ContextAdaptiveParameterBundleRef
    | CrossGraphEvidenceProfileRef
    | dict[str, object],
) -> ArtifactRef:
    """Normalize an IR ref to the complete Core artifact-ref wire model."""
    payload = ref if isinstance(ref, dict) else ref.model_dump(mode="json")
    return ArtifactRef.model_validate(payload)


def _graph_profile_pair(store):
    """Persist one graph under the current and registered predecessor views."""
    ir_store = _ensure_ir_artifact_store(store)
    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["X", "Y"],
        edges=[CausalEdge(src="X", dst="Y")],
    )
    selected_v1 = persist_causal_graph_model(
        ir_store,
        graph,
        return_selected_profile=True,
    )
    selected_v1_1 = persist_causal_graph_model(
        ir_store,
        graph,
        schema_version="1.1",
        return_selected_profile=True,
    )
    assert selected_v1.artifact_id == selected_v1_1.artifact_id
    assert selected_v1.manifest_profile_sha256 != selected_v1_1.manifest_profile_sha256
    return selected_v1, selected_v1_1


def _cross_graph_profile_pair(store):
    """Persist one cross-graph profile under its current and registered views."""
    ir_store = _ensure_ir_artifact_store(store)
    profile = CrossGraphEvidenceProfile(summary=CrossGraphEvidenceSummary())
    selected_v1 = persist_cross_graph_evidence_profile(
        ir_store,
        profile,
        return_selected_profile=True,
    )
    selected_v2_2 = persist_cross_graph_evidence_profile(
        ir_store,
        profile,
        schema_version="2.2",
        return_selected_profile=True,
    )
    assert selected_v1.artifact_id == selected_v2_2.artifact_id
    assert selected_v1.manifest_profile_sha256 != selected_v2_2.manifest_profile_sha256
    return selected_v1, selected_v2_2


def _v1_1_bundle(bundle, inputs):
    """Build a v1.1 fixture bound to the selected manifest profile edge."""
    profile_inputs = [item for item in inputs if item.role == "cross_graph_evidence_profile"]
    selected_ref = None
    if profile_inputs:
        profile_input = profile_inputs[0]
        selected_ref = CrossGraphEvidenceProfileRef(
            artifact_id=profile_input.artifact_id,
            manifest_profile_sha256=profile_input.manifest_profile_sha256,
        )
    payload = bundle.model_dump(mode="python")
    payload["schema_version"] = "1.1"
    payload["selected_cross_graph_profile_ref"] = selected_ref
    return ContextAdaptiveParameterBundleV11.model_validate(payload)


def _persist_v1_1_bundle(store, bundle, *, inputs):
    return persist_context_adaptive_parameter_bundle_v1_1(
        store,
        _v1_1_bundle(bundle, inputs),
        inputs=inputs,
    )


def _persist_unchecked_v1_1_bundle(store, bundle, *, inputs):
    """Persist corrupt cache candidates so the reader's refusal is exercised."""
    versioned = _v1_1_bundle(bundle, inputs)
    return put_json_artifact(
        _ensure_ir_artifact_store(store),
        versioned.model_dump(mode="json"),
        kind="ir.context_adaptive_parameter_bundle",
        schema_name="ir.context_adaptive_parameter_bundle",
        schema_version="1.1",
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
    )


def _persist_and_capture(store, bundle, *, inputs, observed):
    observed["inputs"] = inputs
    observed["bundle"] = bundle
    payload = put_json_artifact(
        _ensure_ir_artifact_store(store),
        bundle.model_dump(mode="json"),
        kind="ir.context_adaptive_parameter_bundle",
        schema_name="ir.context_adaptive_parameter_bundle",
        schema_version="1.2",
        inputs=inputs,
        canon_spec=CanonSpec(forbid_floats=False, exclude_none=False),
    )
    bundle_ref = ContextAdaptiveParameterBundleRef.model_validate(payload)
    observed["bundle_ref"] = bundle_ref
    return bundle_ref


def _cached_request_state(minimal_state, graph_ref, bundle_ref, *, profile_ref=None):
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "target_context": ContextProfile(context_id="control").model_dump(mode="json"),
            "required_parameters": ["beta"],
            "domain": "fiscal",
        }
    )
    state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF] = _core_artifact_ref(graph_ref)
    state.artifacts_index[ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF] = _core_artifact_ref(
        bundle_ref
    )
    if profile_ref is not None:
        state.artifacts_index[ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF] = _core_artifact_ref(
            profile_ref
        )
    return state


def _capture_cache_source(execution_context, tmp_path, name):
    """Create one exact retained source descriptor using the production capture API."""
    source_path = tmp_path / f"{name}.duckdb"
    connection = duckdb.connect(str(source_path))
    try:
        connection.execute("CREATE TABLE ac_skg_versions (version_id INTEGER)")
        connection.execute("INSERT INTO ac_skg_versions VALUES (1)")
    finally:
        connection.close()
    prepared_read = SKGQuery.prepare_read(db_path=source_path, index_dir=tmp_path)
    try:
        source_ref = retain_prepared_skg_read(execution_context.store, prepared_read)
    finally:
        prepared_read.close()
    return source_ref, retained_skg_source_binding(execution_context.store, source_ref)


def _source_unbound_runtime_reuse(execution_context, minimal_state):
    """Persist actual source-unbound v1.1 bundle and selected causal graph."""
    graph_ref, _other_graph_ref = _graph_profile_pair(execution_context.store)
    bundle = ContextAdaptiveParameterBundle(
        target_context=ContextProfile(context_id="control"),
        simulation_domain="fiscal",
        parameters={
            "gamma": EvidenceParameter(name="gamma", value=-1.0, std_error=0.0),
            "beta": EvidenceParameter(name="beta", value=2.0, std_error=0.2),
        },
        applicability={
            "beta": ParameterApplicability(
                parameter_id="beta",
                target_context_id="control",
                transport_status=TransportabilityStatus.IDENTIFIED,
                transport_mode=TransportMode.TRANSPORT_FORMULA,
                transport_confidence=0.6,
                context_distance=0.4,
                is_applicable=True,
                adjustment_required=True,
                uncertainty_multiplier=3.0,
            ),
        },
        unsupported_parameters=["missing"],
    )
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        bundle,
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    state = _cached_request_state(minimal_state, graph_ref, bundle_ref)
    state.params["required_parameters"] = ["gamma", "missing", "beta"]
    state.params["phase15_runtime_backend"] = "numpy"
    return bundle, bundle_ref, state


@pytest.mark.parametrize(("draws", "seed"), [(32, 1), (128, 9)])
def test_source_unbound_reuse_materializes_current_runtime_and_preserves_bundle(
    execution_context, minimal_state, draws, seed
):
    """Real typed CAS bundle reuse recomputes current bridge outputs without selection."""
    bundle, bundle_ref, state = _source_unbound_runtime_reuse(execution_context, minimal_state)
    state.params.update(
        {
            "phase15_runtime_draws": draws,
            "phase15_runtime_seed": seed,
            "literature_priors": {"stale": {}},
            "parameter_uncertainty_multipliers": {"stale": 99},
            "phase15_runtime_backend_used": "old",
            "phase15_runtime_parameter_intervals": {"stale": {}},
            "phase15_runtime_ready": True,
        }
    )
    before = state.model_dump(mode="python")
    with patch(
        "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterSelector"
    ) as selector:
        outcome = ResolveParametersNode().execute(execution_context, state)
    selector.assert_not_called()
    assert outcome.status == "ok"
    assert state.model_dump(mode="python") == before
    assert outcome.state.artifacts_index[ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF].model_dump(
        mode="json"
    ) == bundle_ref.model_dump(mode="json")
    expected = ParameterTransfer.pure_step(
        ParameterTransferData(parameter_bundle=bundle),
        params={"runtime_backend": "numpy", "runtime_draws": draws, "runtime_seed": seed},
    )
    actual = outcome.state.params
    assert actual["literature_priors"] == expected["literature_priors"]
    assert actual["parameter_uncertainty_multipliers"] == expected["uncertainty_multipliers"]
    assert actual["phase15_runtime_parameter_intervals"] == expected["runtime_parameter_intervals"]
    assert actual["phase15_runtime_parameter_intervals"]["beta"]["draws"] == draws
    assert actual["phase15_runtime_backend_used"] == "numpy"
    assert actual["phase15_runtime_ready"] is True
    # Independent arithmetic oracle over typed pre-sampling inputs.
    assert actual["literature_priors"]["beta"]["__intercept__"]["mean"] == 2.0
    assert actual["literature_priors"]["beta"]["__intercept__"]["std"] == pytest.approx(0.6)
    assert actual["literature_priors"]["gamma"]["__intercept__"]["mean"] == -1.0
    assert actual["literature_priors"]["gamma"]["__intercept__"]["std"] == pytest.approx(0.1)
    assert "missing" not in actual["literature_priors"]


def test_source_unbound_reuse_does_not_publish_stale_ready_on_bridge_failure(
    execution_context, minimal_state
):
    """Failure before branch publication preserves the original state and bundle."""
    _bundle, _ref, state = _source_unbound_runtime_reuse(execution_context, minimal_state)
    state.params.update({"phase15_runtime_ready": True, "literature_priors": {"stale": {}}})
    before = state.model_dump(mode="python")
    with (
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterTransfer.pure_step",
            side_effect=RuntimeError("controlled bridge failure"),
        ),
        pytest.raises(RuntimeError, match="controlled bridge failure"),
    ):
        ResolveParametersNode().execute(execution_context, state)
    assert state.model_dump(mode="python") == before


def test_cache_hit_binds_explicit_source_before_legacy_no_request_replay(
    execution_context,
    minimal_state,
    tmp_path,
):
    graph_ref, _other_graph_ref = _graph_profile_pair(execution_context.store)
    source_a, binding_a = _capture_cache_source(execution_context, tmp_path, "source-a")
    source_b, _binding_b = _capture_cache_source(execution_context, tmp_path, "source-b")
    ir_store = _ensure_ir_artifact_store(execution_context.store)
    source_bundle_ref = persist_context_adaptive_parameter_bundle_v1_2(
        ir_store,
        ContextAdaptiveParameterBundleV12(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
            skg_snapshot_ref=binding_a.source_reference,
            skg_version_id=binding_a.source_version_id,
            selected_cross_graph_profile_ref=None,
            selected_skg_source=binding_a,
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                role="causal_graph",
            ),
            input_ref_from_artifact_ref(source_a, role="skg_source_snapshot"),
        ],
    )
    legacy_bundle_ref = persist_context_adaptive_parameter_bundle(
        ir_store,
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
    )
    node = ResolveParametersNode()

    def cached_state(bundle_ref):
        state = minimal_state.model_copy(deep=True)
        state.artifacts_index[ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF] = bundle_ref
        return state, NodeOutcome(status="ok", state=state)

    absent_legacy_state, absent_legacy_outcome = cached_state(legacy_bundle_ref)
    assert node.validate_cache_hit(
        execution_context,
        absent_legacy_state,
        absent_legacy_outcome,
    )

    matching_state, matching_outcome = cached_state(source_bundle_ref)
    matching_state.inputs[SNAPSHOT_INPUT_KEY] = source_a
    assert node.validate_cache_hit(execution_context, matching_state, matching_outcome)

    mismatching_state, mismatching_outcome = cached_state(source_bundle_ref)
    mismatching_state.inputs[SNAPSHOT_INPUT_KEY] = source_b
    assert not node.validate_cache_hit(execution_context, mismatching_state, mismatching_outcome)

    legacy_selected_state, legacy_selected_outcome = cached_state(legacy_bundle_ref)
    legacy_selected_state.inputs[SNAPSHOT_INPUT_KEY] = source_a
    assert not node.validate_cache_hit(
        execution_context,
        legacy_selected_state,
        legacy_selected_outcome,
    )

    malformed_state, malformed_outcome = cached_state(source_bundle_ref)
    malformed_state.inputs[SNAPSHOT_INPUT_KEY] = None  # type: ignore[assignment]
    assert not node.validate_cache_hit(execution_context, malformed_state, malformed_outcome)


def test_skip_when_missing_target_context(execution_context, minimal_state):
    """No params.target_context -> skip."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "required_parameters": ["param_a"],
            },
        },
    )
    outcome = ResolveParametersNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("target_context" in e.message for e in outcome.events)


def test_skip_when_target_context_invalid(execution_context, minimal_state):
    """Invalid target_context payload that cannot parse as ContextProfile -> skip."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "target_context": "not_a_dict",
                "required_parameters": ["beta"],
            },
        },
    )
    outcome = ResolveParametersNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any("target_context" in e.message for e in outcome.events)


def test_skip_when_missing_required_parameters(execution_context, minimal_state):
    """No params.required_parameters -> skip at first guard (target_context absent)."""
    state = minimal_state.model_copy(
        update={
            "params": {},
        },
    )
    outcome = ResolveParametersNode().execute(execution_context, state)
    assert outcome.status == "skip"
    # Without target_context the first guard triggers
    assert len(outcome.events) >= 1


def test_skip_when_required_parameters_empty_list(execution_context, minimal_state):
    """Valid target_context but required_parameters is an empty list -> skip."""
    state = minimal_state.model_copy(
        update={
            "params": {
                "target_context": {"country": "US", "year": 2025},
                "required_parameters": [],
            },
        },
    )
    outcome = ResolveParametersNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert any(
        "required_parameters" in e.message or "parameter" in e.message.lower()
        for e in outcome.events
    )


def test_existing_bundle_requires_valid_cas_artifact(
    execution_context,
    minimal_state,
    artifact_ref_factory,
):
    """A valid persisted bundle reuses; a non-CAS ref cannot claim success."""
    valid_ref = persist_context_adaptive_parameter_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="unknown",
        ),
    )
    valid_state = minimal_state.model_copy(deep=True)
    valid_state.artifacts_index[ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF] = valid_ref

    valid_outcome = ResolveParametersNode().execute(execution_context, valid_state)

    assert valid_outcome.status == "ok"
    assert valid_outcome.state is not valid_state
    assert valid_outcome.state.artifacts_index[
        ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF
    ].model_dump(mode="json") == valid_ref.model_dump(mode="json")
    assert valid_outcome.state.params["phase15_runtime_ready"] is False
    assert "phase15_runtime_ready" not in valid_state.params

    invalid_state = minimal_state.model_copy(deep=True)
    invalid_state.artifacts_index[ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF] = (
        artifact_ref_factory(kind="ir.context_adaptive_parameter_bundle")
    )

    invalid_outcome = ResolveParametersNode().execute(execution_context, invalid_state)

    assert invalid_outcome.status == "skip"


def test_target_context_assertion_is_not_swallowed(
    execution_context, minimal_state, monkeypatch: pytest.MonkeyPatch
):
    state = minimal_state.model_copy(
        update={
            "params": {
                "target_context": {"country": "US", "year": 2025},
                "required_parameters": ["beta"],
            },
        }
    )

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("context-broken")

    monkeypatch.setattr(
        "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ContextProfile.model_validate",
        _boom,
    )

    with pytest.raises(AssertionError, match="context-broken"):
        ResolveParametersNode().execute(execution_context, state)


@pytest.mark.parametrize("select_profile", [False, True])
def test_resolve_parameters_uses_branch_state_for_declared_outputs(
    execution_context, minimal_state, tmp_path, select_profile: bool
):
    graph_ref, _ = _graph_profile_pair(execution_context.store)
    db_path = tmp_path / "skg.duckdb"
    db_path.write_text("", encoding="utf-8")

    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF] = graph_ref
    profile = None
    cross_graph_profile_ref = None
    if select_profile:
        profile = CrossGraphEvidenceProfile(summary=CrossGraphEvidenceSummary())
        cross_graph_profile_ref = persist_cross_graph_evidence_profile(
            _ensure_ir_artifact_store(execution_context.store),
            profile,
        )
        state.artifacts_index[ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF] = cross_graph_profile_ref
    state.params.update(
        {
            "target_context": {
                "context_id": "us-2025",
                "countries": ["US"],
                "publication_year": 2025,
            },
            "required_parameters": ["beta"],
            "skg_db_path": str(db_path),
            "nested": {"baseline": True},
        }
    )
    observed: dict[str, object] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with (
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.branch_state",
            _spy_branch,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.load_causal_graph_model",
            return_value=MagicMock(),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.SKGQuery",
        ) as skg_query_cls,
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterSelector",
        ) as selector_cls,
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.retain_prepared_skg_read",
            side_effect=lambda *_args: observed["source_ref"],
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.retained_skg_source_binding",
            side_effect=lambda *_args: observed["source_binding"],
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.persist_context_adaptive_parameter_bundle_v1_2",
            side_effect=lambda store, bundle, *, inputs: _persist_and_capture(
                store, bundle, inputs=inputs, observed=observed
            ),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterTransferData",
            side_effect=lambda **kwargs: kwargs,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterTransfer.pure_step",
            return_value={
                "literature_priors": {"beta": {"mean": 1.0}},
                "uncertainty_multipliers": {"beta": 1.1},
                "runtime_backend_used": "numpy",
                "runtime_parameter_intervals": {"beta": [0.8, 1.2]},
                "runtime_ready": True,
            },
        ),
    ):
        source_payload_ref = execution_context.store.put_bytes(
            b"{}",
            ArtifactWriteOptions(
                kind="scientist.skg_source_snapshot",
                media_type="application/json",
                schema=CoreSchemaInfo(
                    name="scientist.skg_source_snapshot",
                    version="1.1",
                ),
                producer=ProducerInfo(component="tests.resolve_parameters", version="1.0"),
            ),
            return_selected_profile=True,
        )
        source_ref = ArtifactRef.model_validate(source_payload_ref.model_dump(mode="json"))
        source_binding = RetainedSKGSourceBinding(
            descriptor_ref=source_ref,
            source_reference="snapshot",
            source_sha256="a" * 64,
            source_version_id=1,
            source_binding_schema_version="academic.skg_source_binding.v2",
            query_version="skg-query-read.v3",
            version_identity_kind="content_digest",
        )
        observed["source_ref"] = source_ref
        observed["source_binding"] = source_binding
        prepared_read = skg_query_cls.prepare_read.return_value
        prepared_read.source_snapshot_ref = "snapshot"
        prepared_read.source_snapshot_sha256 = source_binding.source_sha256
        prepared_read.source_binding_schema_version = source_binding.source_binding_schema_version
        prepared_read.query_version = source_binding.query_version
        prepared_read.source_generation_matches.return_value = True
        skg_query = prepared_read.query
        skg_query.latest_skg_version_id.return_value = 1
        skg_query.skg_snapshot_ref.return_value = "snapshot"
        selector_cls.return_value.select_for_context.return_value = (
            None,
            ParameterApplicability(
                parameter_id="beta",
                target_context_id="us-2025",
                transport_status=TransportabilityStatus.UNSUPPORTED,
                transport_mode=TransportMode.NONE,
                transport_confidence=0.0,
                context_distance=0.0,
                is_applicable=False,
                adjustment_required=False,
            ),
        )
        outcome = ResolveParametersNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert observed["write_paths"] == (
        "artifacts_index.context_adaptive_parameter_bundle_ref",
        "params.literature_priors",
        "params.parameter_uncertainty_multipliers",
        "params.phase15_runtime_backend_used",
        "params.phase15_runtime_parameter_intervals",
        "params.phase15_runtime_ready",
    )
    assert state.params["nested"] == {"baseline": True}
    assert ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF not in state.artifacts_index
    produced_bundle_ref = outcome.state.artifacts_index[
        ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF
    ]
    assert isinstance(produced_bundle_ref, ArtifactRef)
    persisted_ir_bundle_ref = ContextAdaptiveParameterBundleRef.model_validate(
        observed["bundle_ref"].model_dump(mode="json")
    )
    expected_bundle_ref = _core_artifact_ref(persisted_ir_bundle_ref)
    emitted_bundle_ref = _core_artifact_ref(produced_bundle_ref)
    assert emitted_bundle_ref.model_dump(mode="json") == expected_bundle_ref.model_dump(mode="json")
    assert outcome.state.params["phase15_runtime_ready"] is True
    persisted_inputs = observed["inputs"]
    assert (
        selector_cls.return_value.select_for_context.call_args.kwargs["cross_graph_profile"]
        == profile
    )
    selected_profile_ref = None
    if select_profile:
        selected_profile_ref = profile_bound_ref(
            execution_context.store,
            cross_graph_profile_ref,
        )
    ir_store = _ensure_ir_artifact_store(execution_context.store)
    persisted_manifest = ir_store.get_manifest(persisted_ir_bundle_ref)
    persisted_bundle = observed["bundle"]
    assert isinstance(persisted_bundle, ContextAdaptiveParameterBundleV12)
    expected_core_inputs = [
        input_ref_from_artifact_ref(
            _core_artifact_ref(graph_ref),
            role="causal_graph",
        )
    ]
    if selected_profile_ref is not None:
        expected_core_inputs.append(
            input_ref_from_artifact_ref(
                _core_artifact_ref(selected_profile_ref),
                role="cross_graph_evidence_profile",
            )
        )
    expected_core_inputs.append(input_ref_from_artifact_ref(source_ref, role="skg_source_snapshot"))
    expected_inputs = [
        IRInputRef.model_validate(item.model_dump(mode="json")) for item in expected_core_inputs
    ]
    assert persisted_inputs == expected_core_inputs
    expected_input_payloads = [item.model_dump(mode="json") for item in expected_inputs]
    assert [
        item.model_dump(mode="json") for item in persisted_manifest.inputs
    ] == expected_input_payloads
    if selected_profile_ref is None:
        assert persisted_bundle.selected_cross_graph_profile_ref is None
    else:
        assert persisted_bundle.selected_cross_graph_profile_ref == selected_profile_ref
    assert persisted_bundle.selected_skg_source == source_binding
    assert persisted_bundle.skg_version_id == 1


def test_cache_hit_requires_exact_graph_profile_and_role(
    execution_context,
    minimal_state,
):
    graph_v1, graph_v2 = _graph_profile_pair(execution_context.store)
    target_context = ContextProfile(context_id="control")
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=target_context,
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_v1.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    cached_state = _cached_request_state(minimal_state, graph_v1, bundle_ref)
    cached_outcome = NodeOutcome(status="ok", state=cached_state)
    node = ResolveParametersNode()

    assert node.validate_cache_hit(execution_context, cached_state, cached_outcome)
    changed_view = _cached_request_state(minimal_state, graph_v2, bundle_ref)
    assert not node.validate_cache_hit(execution_context, changed_view, cached_outcome)
    different_id_ref = profile_bound_ref(
        execution_context.store,
        persist_causal_graph_model(
            _ensure_ir_artifact_store(execution_context.store),
            CausalGraphModel(
                graph_type=GraphType.DAG,
                nodes=["Z", "W"],
                edges=[CausalEdge(src="Z", dst="W")],
            ),
        ),
    )
    different_id = _cached_request_state(minimal_state, different_id_ref, bundle_ref)
    assert not node.validate_cache_hit(execution_context, different_id, cached_outcome)

    for wrong_inputs in (
        [],
        [
            InputRef(
                artifact_id=graph_v1.artifact_id,
                role="wrong_role",
                manifest_profile_sha256=graph_v1.manifest_profile_sha256,
            )
        ],
        [InputRef(artifact_id=graph_v1.artifact_id, role="causal_graph")],
        [
            InputRef(
                artifact_id=graph_v1.artifact_id,
                role="causal_graph",
                manifest_profile_sha256="sha256:" + "f" * 64,
            )
        ],
    ):
        wrong_bundle = _persist_unchecked_v1_1_bundle(
            _ensure_ir_artifact_store(execution_context.store),
            ContextAdaptiveParameterBundle(
                target_context=target_context,
                simulation_domain="fiscal",
                unsupported_parameters=["beta"],
            ),
            inputs=wrong_inputs,
        )
        wrong_state = _cached_request_state(minimal_state, graph_v1, wrong_bundle)
        assert not node.validate_cache_hit(
            execution_context, wrong_state, NodeOutcome(status="ok", state=wrong_state)
        )


def test_cache_hit_requires_exact_cross_graph_profile_and_role(
    execution_context,
    minimal_state,
):
    graph_ref, _other_graph_ref = _graph_profile_pair(execution_context.store)
    profile_v1, profile_v2 = _cross_graph_profile_pair(execution_context.store)
    target_context = ContextProfile(context_id="control")
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=target_context,
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                role="causal_graph",
            ),
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(profile_v1.model_dump(mode="json")),
                role="cross_graph_evidence_profile",
            ),
        ],
    )
    state = _cached_request_state(
        minimal_state,
        graph_ref,
        bundle_ref,
        profile_ref=profile_v1,
    )
    cached = NodeOutcome(status="ok", state=state)
    node = ResolveParametersNode()

    assert node.validate_cache_hit(execution_context, state, cached)
    assert node.execute(execution_context, state).status == "ok"

    changed_view = _cached_request_state(
        minimal_state,
        graph_ref,
        bundle_ref,
        profile_ref=profile_v2,
    )
    assert not node.validate_cache_hit(
        execution_context,
        changed_view,
        NodeOutcome(status="ok", state=changed_view),
    )
    refused = node.execute(execution_context, changed_view)
    assert refused.status == "fail"
    assert refused.error is not None
    assert refused.error.code == "node.invalid_state"
    assert refused.error.details["input"] == ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF

    absent_profile = _cached_request_state(minimal_state, graph_ref, bundle_ref)
    assert not node.validate_cache_hit(
        execution_context,
        absent_profile,
        NodeOutcome(status="ok", state=absent_profile),
    )

    wrong_bundle = _persist_unchecked_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=target_context,
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                role="causal_graph",
            ),
            InputRef(artifact_id=profile_v1.artifact_id, role="wrong_role"),
        ],
    )
    wrong_state = _cached_request_state(
        minimal_state,
        graph_ref,
        wrong_bundle,
        profile_ref=profile_v1,
    )
    assert not node.validate_cache_hit(
        execution_context,
        wrong_state,
        NodeOutcome(status="ok", state=wrong_state),
    )


@pytest.mark.parametrize("corruption", ["malformed", "stale-profile"])
def test_invalid_supplied_graph_ref_is_not_treated_as_absence_or_cache_hit(
    execution_context,
    minimal_state,
    corruption: str,
) -> None:
    graph_v1, _graph_v2 = _graph_profile_pair(execution_context.store)
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_v1.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    if corruption == "malformed":
        supplied_ref = graph_v1.model_copy(update={"kind": "ir.not_a_causal_graph"})
    else:
        supplied_ref = graph_v1.model_copy(update={"manifest_profile_sha256": "sha256:" + "f" * 64})
    state = _cached_request_state(minimal_state, supplied_ref, bundle_ref)
    node = ResolveParametersNode()

    assert not node.validate_cache_hit(
        execution_context,
        state,
        NodeOutcome(status="ok", state=state),
    )
    outcome = node.execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE
    assert "Invalid supplied causal graph reference" in outcome.error.message


@pytest.mark.parametrize(
    "corruption",
    [
        "explicit-null",
        "malformed",
        "wrong-kind",
        "stale-profile",
        "unloadable",
        "incompatible-manifest-schema",
        "incompatible-payload-schema",
    ],
)
def test_invalid_supplied_cross_graph_profile_is_not_absence_or_cache_hit(
    execution_context,
    minimal_state,
    tmp_path,
    corruption: str,
) -> None:
    graph_ref, _graph_v2 = _graph_profile_pair(execution_context.store)
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    state = _cached_request_state(minimal_state, graph_ref, bundle_ref)
    state.params["skg_db_path"] = str(tmp_path / "skg.duckdb")

    if corruption == "explicit-null":
        supplied_profile = None
    elif corruption == "malformed":
        supplied_profile = {"artifact_id": "not-an-artifact-reference"}
    elif corruption == "wrong-kind":
        graph_payload = graph_ref.model_dump(mode="json")
        graph_payload["kind"] = "ir.causal_graph_model"
        supplied_profile = graph_payload
    elif corruption == "stale-profile":
        profile_ref, _profile_v2 = _cross_graph_profile_pair(execution_context.store)
        supplied_profile = profile_ref.model_copy(
            update={"manifest_profile_sha256": "sha256:" + "0" * 64}
        )
    elif corruption == "unloadable":
        supplied_profile = CrossGraphEvidenceProfileRef(artifact_id="sha256:" + "f" * 64)
    elif corruption in {"incompatible-manifest-schema", "incompatible-payload-schema"}:
        # This unchecked Core/IR boundary write deliberately creates a malformed
        # selected input so the typed consumer's refusal is exercised.
        payload = CrossGraphEvidenceProfile(
            summary=CrossGraphEvidenceSummary(),
        ).model_dump(mode="json")
        if corruption == "incompatible-manifest-schema":
            schema_version = "9.9"
        else:
            payload["schema_version"] = "9.9"
            schema_version = "2.1"
        supplied_profile = CrossGraphEvidenceProfileRef.model_validate(
            put_json_artifact(
                _ensure_ir_artifact_store(execution_context.store),
                payload,
                kind="ir.cross_graph_evidence_profile",
                schema_name="ir.cross_graph_evidence_profile",
                schema_version=schema_version,
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )
        )
    state.artifacts_index[ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF] = supplied_profile

    node = ResolveParametersNode()
    cached = NodeOutcome(status="ok", state=state)

    assert node.prepare_cache_input(execution_context, state) is None
    assert not node.validate_cache_hit(execution_context, state, cached)
    outcome = node.execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE
    assert "Invalid supplied cross-graph evidence profile reference" in outcome.error.message


@pytest.mark.parametrize("selector_source", ["params", "artifacts_index"])
def test_explicit_null_graph_selector_is_not_treated_as_absence_or_cache_hit(
    execution_context,
    minimal_state,
    selector_source: str,
) -> None:
    graph_v1, _graph_v2 = _graph_profile_pair(execution_context.store)
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_v1.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    state = _cached_request_state(minimal_state, graph_v1, bundle_ref)
    if selector_source == "params":
        state.artifacts_index.pop(ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF)
        state.params["causal_graph_ref"] = None
    else:
        # Exercise corruption of the in-memory typed index after state parsing.
        state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF] = None  # type: ignore[assignment]
    node = ResolveParametersNode()
    cached_outcome = NodeOutcome(status="ok", state=state)

    assert not node.validate_cache_hit(execution_context, state, cached_outcome)
    outcome = node.execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == node_errors.ERROR_INVALID_STATE
    assert "explicitly null" in outcome.error.message


def test_true_graph_absence_keeps_the_existing_skip_boundary(
    execution_context,
    minimal_state,
) -> None:
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "target_context": ContextProfile(context_id="control").model_dump(mode="json"),
            "required_parameters": ["beta"],
            "domain": "fiscal",
        }
    )

    outcome = ResolveParametersNode().execute(execution_context, state)

    assert outcome.status == "skip"
    assert outcome.error is None
    assert any("No causal graph reference available" in event.message for event in outcome.events)


def test_existing_bundle_reuse_requires_exact_graph_manifest_profile(
    execution_context,
    minimal_state,
):
    graph_v1, graph_v2 = _graph_profile_pair(execution_context.store)
    bundle_ref = _persist_v1_1_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_v1.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    matching = _cached_request_state(minimal_state, graph_v1, bundle_ref)
    mismatching = _cached_request_state(minimal_state, graph_v2, bundle_ref)

    assert ResolveParametersNode().execute(execution_context, matching).status == "ok"
    assert ResolveParametersNode().execute(execution_context, mismatching).status == "skip"


def test_legacy_v1_0_bundle_is_readable_but_not_reused_for_active_request(
    execution_context,
    minimal_state,
) -> None:
    graph_ref, _graph_v2 = _graph_profile_pair(execution_context.store)
    bundle_ref = persist_context_adaptive_parameter_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        ContextAdaptiveParameterBundle(
            target_context=ContextProfile(context_id="control"),
            simulation_domain="fiscal",
            unsupported_parameters=["beta"],
        ),
        inputs=[
            input_ref_from_artifact_ref(
                ArtifactRef.model_validate(graph_ref.model_dump(mode="json")),
                role="causal_graph",
            )
        ],
    )
    state = _cached_request_state(minimal_state, graph_ref, bundle_ref)
    node = ResolveParametersNode()
    cached = NodeOutcome(status="ok", state=state)

    assert isinstance(
        load_context_adaptive_parameter_bundle(
            _ensure_ir_artifact_store(execution_context.store), bundle_ref
        ),
        ContextAdaptiveParameterBundle,
    )
    assert not node.validate_cache_hit(execution_context, state, cached)
    assert node.execute(execution_context, state).status != "ok"


class _WriteCountingStore:
    """Count actual Core writes while forwarding the complete store contract."""

    def __init__(self, store):
        self._store = store
        self.writes: list[tuple[str, str | None]] = []

    def __getattr__(self, name):
        return getattr(self._store, name)

    def put_bytes(self, data, opts, *, return_selected_profile=False):
        self.writes.append(("put_bytes", getattr(opts, "kind", None)))
        return self._store.put_bytes(
            data,
            opts,
            return_selected_profile=return_selected_profile,
        )

    def put_json(self, obj, opts, *, canon_spec=None, return_selected_profile=False):
        self.writes.append(("put_json", getattr(opts, "kind", None)))
        return self._store.put_json(
            obj,
            opts,
            canon_spec=canon_spec,
            return_selected_profile=return_selected_profile,
        )


class _StoreWithoutMemberCopy:
    """Preserve all store behavior except the selected replay copy capability."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        if name == "copy_member_to":
            raise AttributeError(name)
        return getattr(self._store, name)


def _retained_source_request_state(minimal_state, graph_ref, db_path, source_ref=None):
    state = minimal_state.model_copy(deep=True)
    state.artifacts_index[ARTIFACT_RECONCILED_CAUSAL_GRAPH_REF] = graph_ref
    state.params.update(
        {
            "target_context": {
                "context_id": "us-2025",
                "countries": ["US"],
                "publication_year": 2025,
            },
            "required_parameters": ["beta"],
            "skg_db_path": str(db_path),
        }
    )
    if source_ref is not None:
        state.inputs[SNAPSHOT_INPUT_KEY] = source_ref
    return state


@pytest.mark.parametrize("selected_snapshot", [False, True])
def test_selected_replay_and_live_capture_keep_distinct_snapshot_write_paths(
    execution_context,
    minimal_state,
    tmp_path,
    selected_snapshot: bool,
):
    graph_ref, _ = _graph_profile_pair(execution_context.store)
    db_path = tmp_path / ("selected-source.duckdb" if selected_snapshot else "live-source.duckdb")
    source_ref = None
    if selected_snapshot:
        source_ref, source_binding = _capture_cache_source(
            execution_context,
            tmp_path,
            "selected-source",
        )
        db_path = (
            retained_skg_snapshot_directory(execution_context.run.trace_path)
            / f"{source_binding.source_sha256}.duckdb"
        )
    else:
        connection = duckdb.connect(str(db_path))
        try:
            connection.execute("CREATE TABLE ac_skg_versions (version_id INTEGER)")
            connection.execute("INSERT INTO ac_skg_versions VALUES (1)")
        finally:
            connection.close()

    state = _retained_source_request_state(minimal_state, graph_ref, db_path, source_ref)
    counted_store = _WriteCountingStore(execution_context.store)
    guarded_context = replace(
        execution_context,
        store=guard_runtime_cas(counted_store),
    )
    applicability = ParameterApplicability(
        parameter_id="beta",
        target_context_id="us-2025",
        transport_status=TransportabilityStatus.UNSUPPORTED,
        transport_mode=TransportMode.NONE,
        transport_confidence=0.0,
        context_distance=0.0,
        is_applicable=False,
        adjustment_required=False,
    )

    with (
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterSelector"
        ) as selector_cls,
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterTransferData",
            side_effect=lambda **kwargs: kwargs,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.causal.resolve_parameters.ParameterTransfer.pure_step",
            return_value={
                "literature_priors": {"beta": {"mean": 1.0}},
                "uncertainty_multipliers": {"beta": 1.1},
                "runtime_backend_used": "numpy",
                "runtime_parameter_intervals": {"beta": [0.8, 1.2]},
                "runtime_ready": True,
            },
        ),
    ):
        selector_cls.return_value.select_for_context.return_value = (None, applicability)
        outcome = ResolveParametersNode().execute(guarded_context, state)

    assert outcome.status == "ok"
    descriptor_json_writes = [
        call
        for call in counted_store.writes
        if call == ("put_json", "scientist.skg_source_snapshot")
    ]
    assert len(descriptor_json_writes) == (0 if selected_snapshot else 1)
    bundle_writes = [
        call
        for call in counted_store.writes
        if call == ("put_bytes", "ir.context_adaptive_parameter_bundle")
    ]
    assert len(bundle_writes) == 1
    chunk_writes = [
        call for call in counted_store.writes if call == ("put_bytes", "scientist.skg_source_chunk")
    ]
    assert bool(chunk_writes) is (not selected_snapshot)

    bundle_ref = ContextAdaptiveParameterBundleRef.model_validate(
        outcome.state.artifacts_index[ARTIFACT_CONTEXT_ADAPTIVE_PARAMETER_BUNDLE_REF].model_dump(
            mode="json"
        )
    )
    bundle = load_context_adaptive_parameter_bundle(
        _ensure_ir_artifact_store(execution_context.store),
        bundle_ref,
    )
    assert isinstance(bundle, ContextAdaptiveParameterBundleV12)
    if selected_snapshot:
        assert bundle.selected_skg_source is not None
        assert bundle.selected_skg_source.descriptor_ref == source_ref
        assert source_binding.descriptor_ref == source_ref


def test_selected_replay_fails_closed_without_member_copy_before_writing(
    execution_context,
    minimal_state,
    tmp_path,
):
    graph_ref, _ = _graph_profile_pair(execution_context.store)
    source_ref, _binding = _capture_cache_source(
        execution_context,
        tmp_path,
        "missing-copy-source",
    )
    state = _retained_source_request_state(
        minimal_state,
        graph_ref,
        tmp_path / "missing-copy-source.duckdb",
        source_ref,
    )
    counted_store = _WriteCountingStore(execution_context.store)
    incomplete_store = _StoreWithoutMemberCopy(counted_store)
    guarded_context = replace(
        execution_context,
        store=guard_runtime_cas(incomplete_store),
    )

    with pytest.raises(
        RetainedSKGSnapshotError,
        match="retained_skg_member_read_store_required",
    ):
        ResolveParametersNode().execute(guarded_context, state)

    assert counted_store.writes == []
