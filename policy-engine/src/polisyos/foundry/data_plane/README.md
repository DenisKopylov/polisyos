# Foundry data plane

This package prepares and replays selected inputs for Foundry execution. Use
`polisyos.foundry.data_plane` for the exported binding helpers and the public
Foundry execute facade for dispatch; the graph executor owns capture and
consumption records.

| Owner | Responsibility |
| --- | --- |
| [bindings.py](bindings.py) | Resolve selected snapshots/manifests, materialize bindings and reopen their source facts. Fact replay alone does not admit a new use. |
| [selected_tensors.py](selected_tensors.py) | Encode bounded Decimal inputs with explicit dtype, shape and error limits; hash the actual tensor bytes. |
| [method_output_values.py](method_output_values.py) | Fresh-read a selected typed producer output and reconcile its actual consumer argument. |
| [entity_axis.py](entity_axis.py) | Reconcile candidate-scoped typed entity IDs and explicit vector alignment. |
| [selected_method_entity_vector.py](selected_method_entity_vector.py) | Reopen selected source IDs and values, reconstruct their fixed typed axis, and reconcile the aligned bytes with the persisted method-input NPY argument. |

## Direct entity-vector method inputs

The Core manifest 4.0 / Foundry input-bindings 1.5 path reopens the selected
source and typed axis, aligns candidate values, and reconciles the persisted
actual NPY tensor identity. See the [execute README](../execute/README.md#direct-entity-vector-method-inputs)
for candidate status, input bounds and authority limits.

## Method-output transfer

The composed method-output route remains bounded to PURE-to-PURE NumPy scalar
calls in the same graph invocation and step. The selected graph identifies the
earlier producer node and exact returned slot. Typed `MethodOutputPayload` 1.1
preserves its scalar bytes, dtype and producer ABI; `MethodExecutionBundle` 1.3 joins
that output occurrence to the actual consumer input hash. The reader reconciles
those refs and bytes rather than treating a matching value or execution order as
proof. Older payloads remain readable under their own profiles.

Runtime's registered SQL debug view uses the public
`polisyos.foundry.data_plane.read_selected_method_output_value` reader to
reopen the exact selected 1.1 output with explicit `CoreJsonReadLimits`.
The reader verifies the selected manifest and value digests and returns an
immutable scalar in its recorded dtype. It refuses absent or mismatched
profiles. Version 1.0 metric payloads use the historical reader profile.

No implicit unit, dtype, shape or broadcast conversion is supplied. Cross-step,
array, patch-emitting, feedback and overlapping metric-transfer profiles remain
outside this bounded route; N5 retention and authority need their own admission.
The generic state-patch owner remains separate. Helpers do not schedule a method
or issue publication permission. See the [graph owner](../execute/_internal/graph/README.md)
for capture and [execution API](../execute/api.py) for result modes.

## Registered SQL semantic input composition

Foundry input-bindings schema 1.3 couples a registered SQL admission to a
selected manifest. Both SQL profiles require the same snapshot, one step and
`initial_state` ports on `state_path`.

* Manifest 1.0 reopens each selected scalar SQL occurrence and its evidence.
* Manifest 5.0 names the key and value columns for physical agent state.
  Select it with `registered_sql_state_vectors` in the candidate workflow
  parameters. Its `ports` map links model ports to predecessor rules. Each
  rule names the same `entity_id_source_path`. The reader checks every
  selected column against the complete model obligation set, orders rows by
  unique integer ID and reconciles the materialized state with the selected
  model axis. Equal means, row counts or row positions cannot establish that
  alignment. Matching the snapshot to the declared axis does not establish
  population coverage.

Cross-package readers use `polisyos.foundry.data_plane` to call
`align_registered_sql_state_vector_rows_to_axis` and inspect the returned
`AlignedRegisteredSQLStateVectors`. They call
`verify_registered_sql_state_vector_axis` to reconcile the selected axis.

Neither path establishes current permission, external source rights or
publication authority. Existing bindings retain their schema and bytes.
Separate profiles 1.4 and 1.5 carry method inputs and step-qualified inputs.

The bounded execution-source reader supports this same initial-state SQL 1.3
replay through its existing aggregate transfer budget. Its read-only view
charges selected manifests, JSON payloads and parent-bound state blobs through
Core receipts, including repeated transfers. The supported view caps every
semantic/registry JSON artifact at 4 MiB, depth 32 and 100,000 elements, with
512 KiB manifests, and state NPZ members at 16 MiB; the aggregate limit also
applies. Larger profiles refuse instead of reading through an unbounded
fallback. Legacy three-method bounded readers retain their structural API;
this new SQL replay requires the optional semantic-reader capability. These
checks do not replace C105's current-use permission check or grant authority.
