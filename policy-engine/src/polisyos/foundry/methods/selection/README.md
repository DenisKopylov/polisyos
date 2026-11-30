# Foundry Method Selection

`polisyos.foundry.methods.selection` owns method lookup, version resolution,
selection advice, registry persistence, and execution-history feedback.

## Home

- `registry.py` is the canonical method registration path.
- `resolution.py` owns version policies and semver helpers.
- `advisor.py` owns planner-facing ranking and recommendation APIs.
- `history.py` owns execution-history telemetry used by the advisor.
- `cache.py` owns registry persistence cache helpers.
- `cost_model.py` owns selection cost estimates and budgets.

## Registration Path

Builtin catalog families register through `catalog/*/_registry_boot.py` and
call `selection.registry.MethodRegistry.register()` or `register_lazy()`.
`foundry/extensions/registry.py` exposes
`bootstrap_foundry_method_registry()`; when invoked, it discovers external
entry points through `foundry/extensions/discovery.py` under
`polisyos.foundry_methods`. The registry passes the component index through
`methods/components/bridge.py`, which registers valid method classes with
`selection.registry.MethodRegistry`. Selection remains the owner of method
registration and version resolution; extension discovery and component
validation stay at the extension boundary.

## Observation route constraints

`MethodRouteConstraint` is a candidate search constraint. It does not certify a
manifest, observed data, or method validity. The selector rechecks every allowed
method against its actual input contract and preserves the native value-output
gate. The runtime manifest owner derives the constraint from source; direct raw
nested manifests refuse rather than becoming empty hints. An explicit requested
method cannot escape the allowed route.

Cross-component consumers import selection contracts and functions through the
supported `polisyos.foundry.methods.selection` facade. The root
`polisyos.foundry` exports remain available for compatibility. Both facades
lazily expose the same existing owner objects; this entrypoint adds no wrapper,
parser, evidence authority, or change to the selection implementation's maturity.

Selector context v4 binds the complete effective constraint. Selection receipt v2
retains its existing shape and authority labels. Prior context hashes remain
historical; replay requiring current semantics recomputes the v4 context from source.

## Persistent selection history

Online learning uses the interpreter's in-memory execution history. JSONL stores
durable telemetry. A fresh interpreter starts with an empty history and leaves
persisted rows on disk. A consumer can also use an explicitly supplied store.
The default output location is independent of the checkout and installed package:

- macOS: `~/Library/Application Support/PolicyOS/foundry/selection_history/executions.jsonl`
- Linux: `$XDG_STATE_HOME/polisyos/foundry/selection_history/executions.jsonl` when `XDG_STATE_HOME` is absolute; otherwise set it to an absolute path or leave it unset to use `~/.local/state/polisyos/foundry/selection_history/executions.jsonl`.
- Windows: `%LOCALAPPDATA%/PolicyOS/foundry/selection_history/executions.jsonl`; `LOCALAPPDATA` must be set to an absolute path.

Set `POLISYOS_FOUNDRY_STATE_HOME` to an absolute root before the first
`get_global_selection_history()` call. The owner appends
`foundry/selection_history/executions.jsonl` beneath that root. Empty, relative,
unexpandable, or physically unresolvable roots raise a typed error. Existing
symlink roots resolve to their physical target. The persistence writer creates
missing output directories. The lock coordinates threads within one store.
The writer opens the file in append mode. On macOS with Python 3.14.3, two
independent writer processes produced 600 valid, unique JSONL rows in the
bounded concurrency check.

For continuity across interpreter launches, import the selected JSONL once
into a fresh owned store before recording new executions. `import_jsonl()`
validates the entire file before updating history, so malformed or torn JSONL
raises with all existing rows intact. Successful imports append in source order
for each method, and repeated imports intentionally add duplicates. Retain the
original file and verify the imported count and representative successful,
failed and telemetry fields before switching consumers. Use `persist_path` to
choose the output file and `MethodDispatcher(runtime_history=...)` to supply
the store. The store's persistence issues report failed appends.

## Registry typing ABI

`registry.py` is the canonical runtime contract, and its `registry.pyi` is a member
of the single Foundry method-stub generated family. Regenerate it together with
base, canonical composer and both compatibility facades using
`polisyos-tools foundry generate-stubs`; never hand-fix a missing provider symbol.
The generator derives source signatures, actual public exports and Enum semantics;
strict staged consumers check lifecycle exports, entry/factory types, snapshots,
context managers and audit-export path inputs. The former provider stub omitted
`MethodLifecycle` and lagged source defaults/fields/frozen snapshot behavior;
regeneration follows actual source while preserving supported useful API shapes.
