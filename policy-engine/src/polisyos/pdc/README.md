# Runtime Policy Design Case Graph

- Owner: team-policyos-runtime
- Purpose: compile the runtime-owned `RuntimePolicyDesignCase` graph from claim registry, semantic binding, producer pipeline, closeout, contested, deficit, and projection-bound refs; own the neutral Layer 2 `DesignRecordV0` narrow-waist contracts consumed by Scientist, Runtime, and later A-side grounding.
- Authority boundary: the graph is authoritative only for `pdc_graph_structure`; it may not be used for projection authority or claim authority.
- Local verification: `uv run pytest tests/unit/pdc tests/unit/runtime/quality/test_policy_design_case_projection_semantics.py tests/repo_quality/tools/test_compiled_pdc_graph_smoke.py -q`

- `gy_content_hash_rows(columns, rows)` streams the canonical historical `{columns, rows}` envelope
  through the same volatile-field projection as `gy_content_hash`; it accepts built-in JSON row
  sequences and fails closed for unsupported one-shot row values.
- `gy_content_hash_operation_rule_identity()` supplies an opaque process-local discriminator for
  bounded memoization; it is not an authority claim or a persisted identity and returns `None`
  when supported native rule state is unavailable.

## What a graph edge can establish

`compile_runtime_policy_design_case` assembles a graph from the selected registry
and producer references. The producer pipeline can persist that graph.
`build_argument_graph` follows the edges to explain a claim and its warrants.
`build_policy_design_case_projection_from_runtime_graph` reads the same structure
to attribute the public view. Neither reader can issue a claim, qualify a legal
source, admit an effect or grant publication. Those decisions require the
respective claim, legal, method and release owners.

A closeout edge identifies the exact reader verdict supplied to the compiler.
Both readers reconcile that edge with the verdict. A missing or detached edge
cannot make an argument ready. Conditional closeout stays conditional.
This consistency check establishes no independent authority for the issuer.
The neutral design record has a different lifecycle and carries no such grant.
