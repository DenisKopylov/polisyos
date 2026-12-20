"""Check the Phase-2 Foundry vocabulary and read back selected consumption evidence."""

from __future__ import annotations

import hashlib
import json
import sys
from typing import Any


def recompute_foundry_binding_vocabulary() -> dict[str, Any]:
    """Classify the complete method vocabulary without claiming binding execution.

    Registry identities are reconciled with both immutable snapshot views. Input
    contracts come from each real signature and executable annotation; the
    materializer's target registry is a capability map, never the denominator.
    """
    from collections import Counter
    from dataclasses import is_dataclass
    from typing import get_args, get_type_hints

    from pydantic import BaseModel

    from polisyos.foundry.data_plane.bindings import _METHOD_CONTRACT_ALLOW_REGISTRY
    from polisyos.foundry.methods.catalog import ensure_all_methods_registered
    from polisyos.foundry.methods.catalog.causal.protocols import PanelObservationalData
    from polisyos.foundry.methods.selection.advisor import method_accepts_input_contract
    from polisyos.foundry.methods.selection.registry import MethodRegistry

    def inspect_annotation(
        annotation: object, contract_ids: set[str], typed_inputs: set[str]
    ) -> None:
        contract_id = getattr(annotation, "contract_id", None)
        if isinstance(contract_id, str) and contract_id:
            contract_ids.add(contract_id)
        if isinstance(annotation, type) and (
            issubclass(annotation, BaseModel) or is_dataclass(annotation)
        ):
            typed_inputs.add(f"{annotation.__module__}.{annotation.__qualname__}")
        for argument in get_args(annotation):
            inspect_annotation(argument, contract_ids, typed_inputs)

    registry = MethodRegistry.get_instance()
    bootstrap = ensure_all_methods_registered(registry)
    methods: list[dict[str, Any]] = []
    with registry.snapshot_scope() as snapshot:
        signatures = registry.list_all()
        entries = list(snapshot.entries())
        snapshot_signatures = list(snapshot.signatures())
        identities = {(item.fqn, item.abi_digest()) for item in signatures}
        assert (
            identities
            == {(entry.fqn, entry.signature.abi_digest()) for entry in entries}
            == {(item.fqn, item.abi_digest()) for item in snapshot_signatures}
        )
        assert len(identities) == len(signatures) == len(entries) == len(snapshot_signatures)
        for signature in signatures:
            contract_ids = {slot.contract_id for slot in signature.input_slots if slot.contract_id}
            typed_inputs: set[str] = set()
            errors: list[dict[str, str]] = []
            slots = [
                {"name": slot.name, "contract_id": slot.contract_id}
                for slot in signature.input_slots
            ]

            accepts_panel: bool | None = None
            try:
                method = registry.get(signature.fqn)
                for attribute, parameter in (
                    ("materialize_input", "return"),
                    ("pure_step", "state"),
                ):
                    function = getattr(method, attribute, None)
                    if function is None:
                        continue
                    try:
                        hints = get_type_hints(function)
                        inspect_annotation(hints.get(parameter), contract_ids, typed_inputs)
                    except Exception as exc:
                        errors.append(
                            {"surface": attribute, "error": f"{type(exc).__name__}: {exc}"}
                        )
                accepts_panel = method_accepts_input_contract(
                    method, PanelObservationalData.contract_id
                )
            except Exception as exc:
                errors.append({"surface": "registry.get", "error": f"{type(exc).__name__}: {exc}"})
            targets: list[dict[str, Any]] = []
            for contract_id in sorted(contract_ids):
                target = _METHOD_CONTRACT_ALLOW_REGISTRY.get(contract_id)
                if target is None:
                    targets.append({"contract_id": contract_id, "state": "no_materializer_target"})
                    continue
                try:
                    assert target.model_type.contract_id == contract_id
                    target.model_type.model_json_schema()
                    targets.append(
                        {
                            "contract_id": contract_id,
                            "state": "target_schema_resolved",
                            "target_fqn": target.contract_fqn,
                        }
                    )
                except Exception as exc:
                    errors.append({"surface": contract_id, "error": f"{type(exc).__name__}: {exc}"})
                    targets.append({"contract_id": contract_id, "state": "ambiguous"})
            support = (
                "ambiguous"
                if errors
                else "recorded_panel_compatible"
                if accepts_panel
                else "other_typed_contract"
                if contract_ids
                else "typed_input_without_contract_id"
                if typed_inputs
                else "no_concrete_input_contract_declared"
            )
            methods.append(
                {
                    "method_fqn": signature.fqn,
                    "signature_digest": signature.abi_digest(),
                    "input_slots": slots,
                    "typed_input_fqns": sorted(typed_inputs),
                    "contract_targets": targets,
                    "recorded_panel_compatible": accepts_panel,
                    "support_state": support,
                    "errors": errors,
                }
            )
        primary_slots = {
            (row["method_fqn"], slot["name"], slot["contract_id"])
            for row in methods
            for slot in row["input_slots"]
        }
        independent_slots = {
            (entry.fqn, slot.name, slot.contract_id)
            for entry in entries
            for slot in entry.signature.input_slots
        }
        assert primary_slots == independent_slots
        slot_count = sum(len(row["input_slots"]) for row in methods)
        assert slot_count == len(independent_slots)
        assert identities == {(item.fqn, item.abi_digest()) for item in registry.list_all()}, (
            "Method vocabulary changed during executable-input resolution"
        )
    statuses = dict(sorted(Counter(row["support_state"] for row in methods).items()))
    assert statuses == {
        state: sum(row["support_state"] == state for row in methods) for state in statuses
    }
    return {
        "coverage_claim": "full_vocabulary_classified_not_all_methods_executed",
        "denominator_owner": "MethodRegistry after canonical all-method bootstrap",
        "denominator": {
            "list_all": len(signatures),
            "snapshot_entries": len(entries),
            "snapshot_signatures": len(snapshot_signatures),
            "input_slots": slot_count,
            "snapshot_input_slot_identities": len(independent_slots),
        },
        "bootstrap_errors": [str(error) for error in bootstrap.errors],
        "discovery_errors": list(bootstrap.discovery_errors),
        "support_states": statuses,
        "methods": methods,
    }


def validate_foundry_binding_vocabulary(report: dict[str, Any]) -> list[dict[str, str]]:
    """Recompute vocabulary and reject missing, extra, or changed identities/content."""
    expected = recompute_foundry_binding_vocabulary()
    issues: list[dict[str, str]] = []

    def index(payload: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
        result: dict[tuple[str, str], dict[str, Any]] = {}
        rows = payload.get("methods")
        if not isinstance(rows, list):
            issues.append({"code": "c3_method_vocabulary_rows_unreadable"})
            return result
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("method_fqn"), str)
                or not isinstance(row.get("signature_digest"), str)
            ):
                issues.append({"code": "c3_method_vocabulary_row_unreadable"})
                continue
            identity = (row["method_fqn"], row["signature_digest"])
            if identity in result:
                issues.append(
                    {
                        "code": "c3_method_vocabulary_identity_duplicate",
                        "method_fqn": identity[0],
                        "signature_digest": identity[1],
                    }
                )
            result[identity] = row
        return result

    actual_rows, expected_rows = index(report), index(expected)
    for identities, code in (
        (expected_rows.keys() - actual_rows.keys(), "c3_method_vocabulary_identity_missing"),
        (actual_rows.keys() - expected_rows.keys(), "c3_method_vocabulary_identity_extra"),
    ):
        issues.extend(
            {"code": code, "method_fqn": fqn, "signature_digest": digest}
            for fqn, digest in sorted(identities)
        )
    for identity in sorted(actual_rows.keys() & expected_rows.keys()):
        if actual_rows[identity] != expected_rows[identity]:
            issues.append(
                {
                    "code": "c3_method_vocabulary_content_drift",
                    "method_fqn": identity[0],
                    "signature_digest": identity[1],
                }
            )
    if {key: value for key, value in report.items() if key != "methods"} != {
        key: value for key, value in expected.items() if key != "methods"
    }:
        issues.append({"code": "c3_method_vocabulary_basis_drift"})
    return issues


def _phase2_bytes(value: Any) -> bytes:
    from polisyos.core.canon import CanonSpec, to_canonical_bytes

    return to_canonical_bytes(value, CanonSpec(forbid_floats=False, exclude_none=False))


def _phase2_semantic_digest(value: Any) -> str:
    return "semantic:sha256:" + hashlib.sha256(_phase2_bytes(value)).hexdigest()


def _phase2_replace_bound(value: Any, replacements: dict[str, str]) -> Any:
    # Exact identities only. Unknown fields, nulls and empty containers survive.
    if isinstance(value, str):
        return replacements.get(value, value)
    if isinstance(value, list):
        return [_phase2_replace_bound(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _phase2_replace_bound(item, replacements) for key, item in value.items()}
    return value


def _phase2_same_observation_time(value: str, expected: str) -> bool:
    from datetime import datetime

    actual = datetime.fromisoformat(value.replace("Z", "+00:00"))
    bound = datetime.fromisoformat(expected.replace("Z", "+00:00"))
    return actual.tzinfo is not None and bound.tzinfo is not None and actual == bound


def _phase2_cas_projection(
    *,
    store: Any,
    root_ids: list[str],
    readback: dict[str, Any],
) -> dict[str, Any]:
    """Verify the entire current CAS ancestry before projecting owned clocks.

    Raw identities remain in deciding command output. The returned digests are
    explicitly semantic comparison coordinates, never resolvable CAS addresses.
    """
    from polisyos.core.artifacts import ArtifactRef as CoreArtifactRef
    from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
    from polisyos.runtime.quality.workspace.foundry_consumption import (
        _method_evidence_semantics,
    )
    from polisyos.runtime.quality.workspace.scientist_node_adapters import (
        _read_binding,
        _reference_closure,
    )

    request, packet = readback["request"], readback["packet"]
    generated_at = request["generated_at"]
    if packet["generated_at"] != generated_at:
        raise ValueError("phase2_constraint_observation_time_mismatch")
    original_method = request.get("method_consumption")
    replacements: dict[str, str] = {}
    historical_evidence: set[str] = set()
    if original_method is not None:
        expected_hash = (
            "sha256:"
            + hashlib.sha256(
                to_canonical_bytes(
                    original_method,
                    CanonSpec(forbid_floats=False),
                )
            ).hexdigest()
        )
        if packet["method_consumption_hash"] != expected_hash:
            raise ValueError("phase2_constraint_original_method_body_mismatch")
        historical_evidence = {
            row["artifact_id"] for row in original_method["record"]["consumed_method_evidence_refs"]
        }
    elif packet["method_consumption_hash"] is not None:
        raise ValueError("phase2_constraint_method_basis_absent")

    rows: dict[str, tuple[Any, bytes, Any]] = {}
    order: list[str] = []
    active: set[str] = set()
    roots: list[Any] = []

    def visit(identity: str) -> None:
        if identity in active:
            raise ValueError("phase2_cas_ancestry_cycle")
        if identity in rows:
            return
        active.add(identity)
        manifest = store.get_manifest(identity)
        ref = CoreArtifactRef(
            artifact_id=manifest.artifact_id,
            kind=manifest.kind,
            media_type=manifest.media_type,
        )
        binding, raw, manifest = _read_binding(store, ref, identity)
        if manifest.byte_size != len(raw):
            raise ValueError("phase2_cas_manifest_byte_size_mismatch")
        parents = [(str(item.artifact_id), item.role) for item in manifest.inputs]
        if len(parents) != len(set(parents)):
            raise ValueError("phase2_duplicate_cas_parent_identity")
        for parent, _ in parents:
            visit(parent)
        active.remove(identity)
        rows[identity] = (binding, raw, manifest)
        order.append(identity)

    if len(root_ids) != len(set(root_ids)):
        raise ValueError("phase2_duplicate_cas_root_identity")
    for identity in root_ids:
        visit(identity)
        roots.append(rows[identity][0].artifact_ref)
    # Second derivation uses the existing adapter owner, walking actual typed
    # refs and actual manifest parents, rather than the projection traversal.
    independent = _reference_closure(store, roots, "phase2_proof_roots")
    if set(rows) != {str(item.artifact_ref.artifact_id) for item in independent}:
        raise ValueError("phase2_cas_closure_identity_mismatch")
    if not historical_evidence <= rows.keys():
        raise ValueError("phase2_method_evidence_outside_verified_ancestry")
    owned_ids = {
        row["artifact_id"] for row in packet["parent_refs"] if row["role"] != "constraint_source"
    } | {root_ids[0]}
    semantic: dict[str, Any] = {}
    raw_receipts = []
    for identity in order:
        binding, raw, manifest = rows[identity]
        raw_receipts.append(
            {
                "binding": binding.model_dump(mode="json"),
                "manifest": manifest.model_dump(mode="json", by_alias=True),
            }
        )
        source = from_canonical_bytes(raw) if manifest.media_type == "application/json" else None
        if identity in historical_evidence:
            source = from_canonical_bytes(_method_evidence_semantics(raw))
        if identity in owned_ids and manifest.kind.startswith("gy.constraint_"):
            producer = manifest.producer
            if (
                producer is None
                or str(producer.component)
                != "polisyos.runtime.quality.workspace.foundry_consumption.ConstraintStoreIngestor"
            ):
                raise ValueError("phase2_constraint_projection_owner_mismatch")
            if manifest.kind == "gy.constraint_store":
                if source["generated_at"] != generated_at:
                    raise ValueError("phase2_constraint_observation_time_mismatch")
                source["generated_at"] = "observed:current_constraint_evaluation"
                if original_method is not None:
                    method_projection = _phase2_replace_bound(original_method, replacements)
                    source["method_consumption_hash"] = _phase2_semantic_digest(method_projection)
            elif manifest.kind == "gy.constraint_obligation_graph":
                graph = source["source_payload"]
                if not _phase2_same_observation_time(graph["generated_at"], generated_at):
                    raise ValueError("phase2_obligation_graph_observation_time_mismatch")
                graph["generated_at"] = "observed:current_constraint_evaluation"
                for collection in ("candidate_ledger", "deferred_or_rejected"):
                    for item in graph[collection]:
                        if not _phase2_same_observation_time(item["observed_at"], generated_at):
                            raise ValueError("phase2_obligation_member_observation_time_mismatch")
                        item["observed_at"] = "observed:current_constraint_evaluation"
        if source is None:
            body_digest = "semantic:sha256:" + hashlib.sha256(raw).hexdigest()
            body = {"raw_content_sha256": hashlib.sha256(raw).hexdigest(), "byte_size": len(raw)}
        else:
            body = _phase2_replace_bound(source, replacements)
            body_digest = _phase2_semantic_digest(body)
        replacements[identity] = body_digest
        replacements["cas://" + identity] = "semantic-ref:" + body_digest
        projected_manifest = _phase2_replace_bound(
            manifest.model_dump(mode="json", by_alias=True),
            replacements,
        )
        del projected_manifest["created_at"]
        projected_manifest["integrity"]["sha256"] = body_digest
        # The raw length has already been verified. The comparison body may
        # differ only by the declared observed-time/evidence-time projections.
        projected_manifest["byte_size"] = (
            len(_phase2_bytes(body)) if source is not None else len(raw)
        )
        semantic[identity] = {
            "content_semantic_digest": body_digest,
            "manifest_semantic_digest": _phase2_semantic_digest(projected_manifest),
            "payload": body,
            "manifest": projected_manifest,
        }
    projected_request = _phase2_replace_bound(request, replacements)
    projected_request["generated_at"] = "observed:current_constraint_evaluation"
    print(
        json.dumps(
            {
                "proof_id": "c3-constraint-and-consumption-cas-readback",
                "actual_readback": readback,
                "raw_closure": raw_receipts,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )
    return {
        "roots": [semantic[identity] for identity in root_ids],
        "request": projected_request,
        "closure": sorted(
            semantic.values(),
            key=lambda row: (
                row["content_semantic_digest"],
                row["manifest_semantic_digest"],
            ),
        ),
        "closure_count": len(rows),
        "independent_closure_count": len(
            {str(item.artifact_ref.artifact_id) for item in independent}
        ),
        "projection_policy": {
            "semantic_digests_are_cas_addresses": False,
            "raw_custody_evidence": "complete_deciding_command_output",
            "observed_fields": [
                "ArtifactManifest.created_at",
                "constraint_request.generated_at",
                "constraint_store.generated_at",
                "obligation_graph.generated_at",
                "obligation_graph.candidate_ledger[].observed_at",
                "obligation_graph.deferred_or_rejected[].observed_at",
            ],
            "method_evidence_timing": "existing _method_evidence_semantics after actual replay verification; no cost authority",
        },
    }


def _phase2_constraint_readback(
    *,
    result: Any,
    loop: Any,
    store: Any,
    expected_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from polisyos.core.canon import from_canonical_bytes
    from polisyos.runtime.quality.workspace.foundry_consumption import (
        FOUNDRY_CONSUMPTION_RULE_VERSION,
        FoundryConsumptionResult,
    )

    admission = result.constraint_admission
    if admission is None:
        raise ValueError("phase2_constraint_admission_missing")
    readback = from_canonical_bytes(loop.readback_constraint_admission(admission))
    if readback["schema_version"] != "policyos.gy.phase2.ConstraintReadback.v1":
        raise ValueError("phase2_constraint_readback_schema_mismatch")
    packet = readback["packet"]
    if not (
        packet["workspace_id"]
        == readback["request"]["workspace_id"]
        == admission.workspace_id
        == result.workspace_id
    ):
        raise ValueError("phase2_constraint_workspace_binding_mismatch")
    if expected_request is not None and readback["request"]["design_problem"] != expected_request:
        raise ValueError("phase2_constraint_original_request_mismatch")
    identity = str(admission.artifact_ref.artifact_id)
    if from_canonical_bytes(store.get_bytes(identity)) != packet:
        raise ValueError("phase2_constraint_full_payload_mismatch")
    if packet["decision"] != admission.decision.model_dump(mode="json"):
        raise ValueError("phase2_constraint_decision_payload_mismatch")
    decision = packet["decision"]
    expected = (
        [
            *decision["blocking_constraint_ids"],
            *decision["limiting_constraint_ids"],
            *decision["warning_constraint_ids"],
        ]
        if (decision["blocks_promotion"] or decision["downgrades_authority"])
        else []
    )
    blockers = [item for item in result.search_blockers if item.blocked_port == "constraint_store"]
    actual = [item.missing_input for item in blockers]
    if (
        len(expected) != len(set(expected))
        or len(actual) != len(set(actual))
        or set(expected) != set(actual)
    ):
        raise ValueError("phase2_constraint_decision_not_consumed")
    if any(item.applicability_result_ref != identity for item in blockers):
        raise ValueError("phase2_constraint_blocker_receipt_mismatch")
    if not {item.blocker_id for item in blockers} <= set(
        result.terminal_state.blocking_obligations
    ):
        raise ValueError("phase2_constraint_terminal_dropped_blockers")
    roots = [identity]
    if result.method_output_consumption_ref is not None:
        consumption_id = result.method_output_consumption_ref.artifact_id
        from polisyos.core.artifacts.manifest import SchemaInfo
        from polisyos.core.canon import CanonSpec, to_canonical_bytes

        sealed = from_canonical_bytes(
            loop.readback_method_consumption(result.method_output_consumption_ref)
        )
        actual_bytes = store.get_bytes(consumption_id)
        if actual_bytes != to_canonical_bytes(
            {"schema_version": FOUNDRY_CONSUMPTION_RULE_VERSION, **sealed},
            CanonSpec(forbid_floats=False),
        ):
            raise ValueError("phase2_consumption_differed_from_actual_owner_seal")
        raw = from_canonical_bytes(actual_bytes)
        if raw.pop("schema_version") != FOUNDRY_CONSUMPTION_RULE_VERSION:
            raise ValueError("phase2_consumption_epoch_mismatch")
        consumption = FoundryConsumptionResult.model_validate(raw)
        if (
            consumption.record != result.method_output_consumption_record
            or consumption.authority_boundary != result.authority_boundary
            or consumption.input_provenance != result.foundry_input_provenance
            or consumption.constraint_admission_ref is None
            or consumption.constraint_admission_ref.artifact_id != identity
            or consumption.constraint_decision != admission.decision
        ):
            raise ValueError("phase2_consumption_full_loop_readback_mismatch")
        manifest = store.get_manifest(consumption_id)
        if (
            manifest.kind != "gy.method_output_consumption"
            or manifest.artifact_schema
            != SchemaInfo(
                name="policyos.gy.phase2.MethodOutputConsumptionRecord",
                version="3.0",
            )
            or manifest.producer is None
            or str(manifest.producer.component)
            != "polisyos.runtime.quality.workspace.foundry_consumption.FoundryMethodOutputConsumer"
            or manifest.producer.version != FOUNDRY_CONSUMPTION_RULE_VERSION
        ):
            raise ValueError("phase2_consumption_producer_mismatch")
        expected_parents = [
            (ref.artifact_id, role)
            for role, refs in (
                ("method_result", consumption.record.consumed_method_output_refs),
                ("method_evidence", consumption.record.consumed_method_evidence_refs),
                ("measurement_root", consumption.record.measurement_root_refs),
                ("input_binding", [consumption.input_binding_receipt_ref]),
                ("constraint_store", [consumption.constraint_admission_ref]),
            )
            for ref in refs
        ]
        if [(str(item.artifact_id), item.role) for item in manifest.inputs] != expected_parents:
            raise ValueError("phase2_consumption_complete_parents_mismatch")
        roots.append(consumption_id)
    elif result.method_output_consumption_record is not None:
        raise ValueError("phase2_consumption_record_without_receipt")
    return _phase2_cas_projection(store=store, root_ids=roots, readback=readback)
