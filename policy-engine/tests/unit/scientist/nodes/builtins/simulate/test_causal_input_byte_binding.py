"""Actual CAS input binding controls; these do not issue evaluation authority."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from polisyos.core.artifacts import ArtifactRef, PutOptions, SchemaInfo
from polisyos.core.canon import CanonSpec
from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import (
    RunCausalEvaluationNode,
    _actual_causal_input_identities,
    _append_input_ref,
    _load_observational_data,
)


def test_selected_typed_view_survives_resolver_loader_and_lineage(execution_context, minimal_state):
    import numpy as np

    from polisyos.foundry.methods.causal import PanelObservationalData
    from polisyos.ir.observation import OBSERVATION_METHOD_INPUT_KIND

    data = PanelObservationalData(
        outcome=np.arange(12, dtype=float).reshape(4, 3),
        treatment=np.array([1, 1, 0, 0]),
        time_treatment=1,
    )
    store = execution_context.store
    first = store.put_json(
        data.model_dump(mode="json"),
        PutOptions(kind=OBSERVATION_METHOD_INPUT_KIND, media_type="application/json"),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    selected = store.put_json(
        data.model_dump(mode="json"),
        PutOptions(kind="ir.observational_data", media_type="application/json"),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    assert first.artifact_id == selected.artifact_id
    assert store.get_manifest(selected.artifact_id).kind == first.kind
    assert store.get_manifest(selected).kind == selected.kind
    state = _state(minimal_state, selected)
    assert _actual_causal_input_identities(state, store=store)
    loaded = _load_observational_data(
        execution_context, state, "causal.inference.did.standard@1.0.0"
    )
    np.testing.assert_array_equal(loaded.outcome, data.outcome)
    lineage = []
    _append_input_ref(lineage, artifact_ref=selected, role="selected-source")
    assert lineage[0].manifest_profile_sha256 == selected.manifest_profile_sha256
    assert lineage[0].artifact_id == selected.artifact_id


from polisyos.scientist.nodes.builtins.state_keys import (
    INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF,
    INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF,
)


def _persist(store, kind="ir.observational_data", index=0):
    return store.put_json(
        {"source": index},
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name="binding-fixture", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )


def _state(state, ref, *, inputs=None, artifacts_index=None):
    return state.model_copy(
        update={
            "observational_data_ref": ref,
            "inputs": inputs or {},
            "artifacts_index": artifacts_index or {},
        }
    )


def test_resolved_source_uses_actual_bytes(execution_context, minimal_state):
    store = execution_context.store
    ref = _persist(store)
    state = _state(minimal_state, ref)
    digest = "sha256:" + sha256(store.get_bytes(ref)).hexdigest()
    assert _actual_causal_input_identities(state, store=store) == ((str(ref.artifact_id), digest),)
    # Equality is a property of this declared Core CAS byte profile. A PDC
    # semantic projection has a different owner and is not inferred here.


def test_complete_optional_source_set_resolves_all_refs(execution_context, minimal_state):
    store = execution_context.store
    refs = [
        _persist(store, kind, i)
        for i, kind in enumerate(
            [
                "ir.observational_data",
                "foundry.ukraine_method_input",
                "foundry.ukraine_method_input_bundle",
                "foundry.ukraine_intake_receipt",
            ]
        )
    ]
    state = _state(
        minimal_state,
        refs[0],
        inputs={
            INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: refs[1],
            INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: refs[2],
        },
        artifacts_index={"ukraine_foundry_intake_receipt_ref": refs[3]},
    )
    assert _actual_causal_input_identities(state, store=store) == tuple(
        (str(ref.artifact_id), "sha256:" + sha256(store.get_bytes(ref)).hexdigest()) for ref in refs
    )
    for key in state.inputs:
        partial = state.model_copy(
            update={"inputs": {k: v for k, v in state.inputs.items() if k != key}}
        )
        with pytest.raises(ValueError, match="incomplete"):
            _actual_causal_input_identities(partial, store=store)


def test_selected_d2_contract_alias_is_one_identity_and_reaches_eval_safety(
    execution_context, minimal_state, tmp_path
):
    """The same exact panel ref fills the observation and selected-contract roles."""
    from polisyos.foundry.data_plane import load_ukraine_foundry_intake
    from tests._helpers.ukraine_foundry_intake import _ukraine_intake_manifests

    store = execution_context.store
    intake = load_ukraine_foundry_intake(
        store,
        stage_manifests=_ukraine_intake_manifests(tmp_path),
        allowed_root=tmp_path,
    )
    selected_ref = intake.method_contract_refs["d2_panel_observational"]
    bundle_ref = intake.method_input_bundle_ref
    receipt_ref = intake.receipt_ref
    method_fqn = "causal.inference.did.standard@1.0.0"
    state = _state(
        minimal_state,
        selected_ref,
        inputs={
            INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: selected_ref,
            INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: bundle_ref,
        },
        artifacts_index={"ukraine_foundry_intake_receipt_ref": receipt_ref},
    ).model_copy(
        update={
            "causal_method_fqn": method_fqn,
            "params": {
                "ukraine_foundry_method_selection": {
                    "contract_key": "d2_panel_observational",
                    "method_fqn": method_fqn,
                }
            },
        }
    )

    expected = tuple(
        (str(ref.artifact_id), "sha256:" + sha256(store.get_bytes(ref)).hexdigest())
        for ref in (selected_ref, bundle_ref, receipt_ref)
    )
    identities = _actual_causal_input_identities(state, store=store)
    assert identities == expected
    assert len(identities) == len(set(identities)) == 3

    outcome = RunCausalEvaluationNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.details["blocker_codes"] == [
        "polisyos.eval_safety.execution_context_missing@1.0.0"
    ]


def test_selected_d2_contract_alias_requires_the_same_manifest_profile(
    execution_context, minimal_state
):
    """Equal content under a second selected manifest is not the chosen input."""
    store = execution_context.store
    payload = {"source": 33}
    selected_ref = store.put_json(
        payload,
        PutOptions(
            kind="foundry.ukraine_method_input",
            media_type="application/json",
            schema=SchemaInfo(name="selected-panel", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    different_profile_ref = store.put_json(
        payload,
        PutOptions(
            kind="foundry.ukraine_method_input",
            media_type="application/json",
            schema=SchemaInfo(name="other-panel-view", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    assert different_profile_ref.artifact_id == selected_ref.artifact_id
    assert different_profile_ref.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
    method_fqn = "causal.inference.did.standard@1.0.0"
    state = _state(
        minimal_state,
        selected_ref,
        inputs={
            INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: different_profile_ref,
            INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: _persist(
                store, "foundry.ukraine_method_input_bundle", 34
            ),
        },
        artifacts_index={
            "ukraine_foundry_intake_receipt_ref": _persist(
                store, "foundry.ukraine_intake_receipt", 35
            )
        },
    ).model_copy(
        update={
            "causal_method_fqn": method_fqn,
            "params": {
                "ukraine_foundry_method_selection": {
                    "contract_key": "d2_panel_observational",
                    "method_fqn": method_fqn,
                }
            },
        }
    )

    outcome = RunCausalEvaluationNode().execute(execution_context, state)
    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.details["input_binding_issues"] == [
        "observational_data_ref:selected_contract_ref_mismatch"
    ]


def test_selected_d2_contract_alias_does_not_allow_duplicates_in_other_roles(
    execution_context, minimal_state
):
    """A selected panel ref cannot also satisfy the bundle's different type."""
    store = execution_context.store
    selected_ref = _persist(store, "foundry.ukraine_method_input", 36)
    method_fqn = "causal.inference.did.standard@1.0.0"
    state = _state(
        minimal_state,
        selected_ref,
        inputs={
            INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: selected_ref,
            INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: selected_ref,
        },
        artifacts_index={
            "ukraine_foundry_intake_receipt_ref": _persist(
                store, "foundry.ukraine_intake_receipt", 37
            )
        },
    ).model_copy(
        update={
            "causal_method_fqn": method_fqn,
            "params": {
                "ukraine_foundry_method_selection": {
                    "contract_key": "d2_panel_observational",
                    "method_fqn": method_fqn,
                }
            },
        }
    )

    with pytest.raises(ValueError, match="causal input byte/manifest identity mismatch"):
        _actual_causal_input_identities(state, store=store)


def test_selected_foundry_branch_cannot_be_silently_skipped_when_inputs_are_missing(
    execution_context, minimal_state
):
    node = RunCausalEvaluationNode()

    unselected = node.execute(execution_context, minimal_state)
    assert unselected.status == "skip"
    ordinary_observation = node.execute(
        execution_context,
        minimal_state.model_copy(
            update={"observational_data_ref": _persist(execution_context.store)}
        ),
    )
    assert ordinary_observation.status == "fail"
    assert ordinary_observation.error is not None
    assert ordinary_observation.error.details["blocker_codes"] == [
        "polisyos.eval_safety.execution_context_missing@1.0.0"
    ]

    selected_d2 = minimal_state.model_copy(
        update={
            "params": {
                "ukraine_foundry_method_selection": {
                    "contract_key": "d2_panel_observational",
                    "method_fqn": "causal.inference.did.standard@1.0.0",
                }
            }
        }
    )
    refusal = node.execute(execution_context, selected_d2)
    assert refusal.status == "fail"
    assert refusal.error is not None
    assert refusal.error.details["input_binding_issues"] == [
        f"inputs.{INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF}",
        f"inputs.{INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF}",
        "artifacts_index.ukraine_foundry_intake_receipt_ref",
        "observational_data_ref",
        "causal_method_fqn",
    ]

    store = execution_context.store
    selected_contract_ref = _persist(store, "foundry.ukraine_method_input", 4)
    bundle_ref = _persist(store, "foundry.ukraine_method_input_bundle", 5)
    receipt_ref = _persist(store, "foundry.ukraine_intake_receipt", 6)
    selected_method_fqn = "causal.inference.did.standard@1.0.0"
    selected_inputs = {
        INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: selected_contract_ref,
        INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: bundle_ref,
    }
    selected_artifacts = {"ukraine_foundry_intake_receipt_ref": receipt_ref}
    selected_params = {
        "ukraine_foundry_method_selection": {
            "contract_key": "d2_panel_observational",
            "method_fqn": selected_method_fqn,
        }
    }
    ref_mismatch = node.execute(
        execution_context,
        minimal_state.model_copy(
            update={
                "params": selected_params,
                "inputs": selected_inputs,
                "artifacts_index": selected_artifacts,
                "observational_data_ref": _persist(store, "ir.observational_data", 7),
                "causal_method_fqn": selected_method_fqn,
            }
        ),
    )
    assert ref_mismatch.status == "fail"
    assert ref_mismatch.error is not None
    assert ref_mismatch.error.details["input_binding_issues"] == [
        "observational_data_ref:selected_contract_ref_mismatch"
    ]

    method_mismatch = node.execute(
        execution_context,
        minimal_state.model_copy(
            update={
                "params": selected_params,
                "inputs": selected_inputs,
                "artifacts_index": selected_artifacts,
                "observational_data_ref": selected_contract_ref,
                "causal_method_fqn": "causal.inference.did.standard@2.0.0",
            }
        ),
    )
    assert method_mismatch.status == "fail"
    assert method_mismatch.error is not None
    assert method_mismatch.error.details["input_binding_issues"] == [
        "causal_method_fqn:selection_mismatch"
    ]

    selected_other = minimal_state.model_copy(
        update={
            "params": {
                "ukraine_foundry_method_selection": {
                    "contract_key": "other_selected_contract",
                    "method_fqn": "foundry.methods.example",
                }
            },
            "inputs": {
                INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: _persist(
                    store, "foundry.ukraine_method_input", 1
                ),
                INPUT_UKRAINE_FOUNDRY_METHOD_BUNDLE_REF: _persist(
                    store, "foundry.ukraine_method_input_bundle", 2
                ),
            },
            "artifacts_index": {
                "ukraine_foundry_intake_receipt_ref": _persist(
                    store, "foundry.ukraine_intake_receipt", 3
                ),
            },
        }
    )
    assert node.execute(execution_context, selected_other).status == "skip"
    stale_selected_other = selected_other.model_copy(
        update={
            "observational_data_ref": _persist(store, "ir.observational_data", 8),
            "causal_method_fqn": "causal.inference.did.standard@1.0.0",
        }
    )
    stale_refusal = node.execute(execution_context, stale_selected_other)
    assert stale_refusal.status == "fail"
    assert stale_refusal.error is not None
    assert stale_refusal.error.details["input_binding_issues"] == [
        "observational_data_ref:stale_for_non_observational_selection",
        "causal_method_fqn:stale_for_non_observational_selection",
    ]

    removed_selection = minimal_state.model_copy(
        update={
            "inputs": {INPUT_UKRAINE_SELECTED_METHOD_CONTRACT_REF: selected_contract_ref},
            "observational_data_ref": selected_contract_ref,
            "causal_method_fqn": selected_method_fqn,
        }
    )
    removed_selection_refusal = node.execute(execution_context, removed_selection)
    assert removed_selection_refusal.status == "fail"
    assert removed_selection_refusal.error is not None
    assert removed_selection_refusal.error.details["input_binding_issues"] == [
        "params.ukraine_foundry_method_selection:missing_for_selected_contract"
    ]
    removed_selection_crossed = node.execute(
        execution_context,
        minimal_state.model_copy(
            update={
                "inputs": selected_inputs,
                "artifacts_index": selected_artifacts,
                "observational_data_ref": _persist(store, "ir.observational_data", 9),
                "causal_method_fqn": selected_method_fqn,
            }
        ),
    )
    assert removed_selection_crossed.status == "fail"
    assert removed_selection_crossed.error is not None
    assert removed_selection_crossed.error.details["input_binding_issues"] == [
        "params.ukraine_foundry_method_selection:missing_for_selected_contract"
    ]


@pytest.mark.parametrize("mutation", ["ghost", "kind", "media_type", "bytes", "size", "integrity"])
def test_invalid_source_refuses_before_verifier_load_or_job(
    execution_context, minimal_state, monkeypatch, mutation
):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    store = execution_context.store
    ref = _persist(store)
    if mutation == "ghost":
        ref = ArtifactRef(
            artifact_id="sha256:" + "0" * 64, kind=ref.kind, media_type=ref.media_type
        )
    elif mutation in {"kind", "media_type"}:
        ref = ref.model_copy(update={mutation: "wrong"})
    else:
        # Exercise the public store read boundary against an altered backend
        # projection. The real FileSystemCAS remains the source of every read.
        if mutation == "bytes":
            original = store.get_bytes
            monkeypatch.setattr(store, "get_bytes", lambda r: original(r) + b" ")
        else:
            original = store.get_manifest

            def altered(r):
                manifest = original(r)
                if mutation == "size":
                    return manifest.model_copy(update={"byte_size": manifest.byte_size + 1})
                return manifest.model_copy(
                    update={"integrity": manifest.integrity.model_copy(update={"sha256": "0" * 64})}
                )

            monkeypatch.setattr(store, "get_manifest", altered)
    node = RunCausalEvaluationNode()
    # A favorable but untrusted offered context is useful only as a negative.
    verifier, loader, job = Mock(), Mock(), Mock()
    offered = SimpleNamespace(
        mode_resolution=SimpleNamespace(status="accepted"),
        evaluator_owner_id=node.spec.metadata.component_id,
    )
    ctx = SimpleNamespace(
        **{
            **vars(execution_context),
            "eval_safety_execution_context": offered,
            "eval_safety_verifier": verifier,
        }
    )
    monkeypatch.setattr(owner, "_load_observational_data", loader)
    monkeypatch.setattr(owner, "run_job", job)
    outcome = node.execute(ctx, _state(minimal_state, ref))
    assert outcome.status == "fail"
    assert outcome.error.details["blocker_codes"] == [
        "polisyos.eval_safety.execution_input_resolution_failed@1.0.0"
    ]
    verifier.require_admission.assert_not_called()
    loader.assert_not_called()
    job.assert_not_called()


@pytest.mark.parametrize(
    "variant", ["wrong_hash", "missing", "extra", "duplicate", "provenance_duplicate"]
)
def test_offered_input_denominator_refuses_before_verifier(
    execution_context, minimal_state, monkeypatch, variant
):
    from polisyos.scientist.nodes.builtins.simulate import run_causal_evaluation as owner

    ref = _persist(execution_context.store)
    identity = SimpleNamespace(artifact_id=str(ref.artifact_id), content_hash=str(ref.artifact_id))
    refs = [identity]
    provenance = [SimpleNamespace(input_ref=identity, predicate_provenance="recomputed")]
    if variant == "wrong_hash":
        refs = [
            SimpleNamespace(artifact_id=identity.artifact_id, content_hash="sha256:" + "0" * 64)
        ]
    elif variant == "missing":
        refs = []
    elif variant == "extra":
        refs += [
            SimpleNamespace(artifact_id="sha256:" + "0" * 64, content_hash="sha256:" + "0" * 64)
        ]
    elif variant == "duplicate":
        refs += refs
    else:
        provenance += provenance
    node = RunCausalEvaluationNode()
    offered = SimpleNamespace(
        mode_resolution=SimpleNamespace(status="accepted"),
        evaluator_owner_id=node.spec.metadata.component_id,
        evaluation_input_refs=refs,
        evaluation_input_provenance=provenance,
        attempt_class="non_simulation",
    )
    verifier, loader, job = Mock(), Mock(), Mock()
    ctx = SimpleNamespace(
        **{
            **vars(execution_context),
            "eval_safety_execution_context": offered,
            "eval_safety_verifier": verifier,
        }
    )
    monkeypatch.setattr(owner, "_load_observational_data", loader)
    monkeypatch.setattr(owner, "run_job", job)
    outcome = node.execute(ctx, _state(minimal_state, ref))
    assert outcome.status == "fail"
    assert outcome.error.details["blocker_codes"] == [
        "polisyos.eval_safety.execution_context_binding_mismatch@1.0.0"
    ]
    verifier.require_admission.assert_not_called()
    loader.assert_not_called()
    job.assert_not_called()
