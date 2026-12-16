# Obligation Graph

- Last updated: 2026-05-28

`polisyos.obligation_graph` is the W6.C owner for C38 obligation explosion
control. It compiles W6.A facet snapshots, W6.B governed rule snapshots, and
raw producer/critic/reviewer/LLM candidates into a typed `ObligationGraph`.

The module is internal by default. Its public contract inside the repository is
the three-tier ledger:

- candidate ledger: append-only, unbounded, raw `source_class`, never a closeout
  blocker;
- bundle ledger: canonicalized and deduplicated by
  `(family, scope, authority_profile, temporal_window, remedy_path)` for unbound inputs.
  Grammar cases add the exact case, applicability scope, issuer profile and
  window. Components also retain the intervention id and source digest.
- blocking frontier: complexity-budgeted and source-ceiling-gated.

Authority boundary: the graph is authoritative for obligation visibility,
bundle deduplication, and frontier selection. It is not domain evidence, legal
authority, claim support, method validity, participation legitimacy, or
projection authority.

A grammar snapshot carries every axis of its own case or component. The
compiler reconciles the declared concepts and source references, reconstructs
the typed facet set and checks the projected population, territory and time.
Missing or conflicting inputs require recompilation. These checks establish
internal consistency only. The source owners remain responsible for admission.

The rule scope and case scope answer different questions. Neither overwrites
the other. Equal-priority selection uses the rule coordinates before any
case-specific digest so a new case id cannot reorder unrelated obligations.

On the two live data compiler routes, the catalog owner checks the full
governed selection and its logic digests before the graph applies predicates.
Graph telemetry records the governed ids, which ids did not match the supplied
inputs, and a digest of the full catalog including ownership and scope. The
existing catalog reference alone covers only ids, status and logic. A missing
match establishes neither non-applicability nor fulfillment. It does not verify an institution or establish whether
a norm is in force. A direct graph built from a subset has no catalog guarantee.

Each bundle must have exactly one matching frontier or deferral record.
A budget postpones work. Mandatory duties outside the frontier still block
Phase 2 promotion, including when only the full stored constraint basis fits.
The data report records selection issues and binds the budget and deferred
duties into its input digest. Its specifications remain usable as candidate
requirements. Claim support, source access, applicable law and method validity
still need their respective evidence owners.
