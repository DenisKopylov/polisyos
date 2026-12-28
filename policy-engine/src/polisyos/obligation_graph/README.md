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
- candidate frontier: budgeted proposal bundles with no closeout effect;
- blocking frontier: reserved for a receiver-verified source basis, which is not
  available on the current public compiler path.

The v2 graph records `source_basis_status=not_established` and does not promote
any bundle into the blocking frontier. A supplied case or its content hash can
show consistency, but cannot by itself prove the canonical producer ran. The
candidate ledger, bundles, proposed selection, and reasons for deferral remain
available for further design work. The graph is not domain evidence, legal
authority, claim support, method validity, participation legitimacy, projection
authority, or a closeout decision.

Telemetry reports a rate or ratio as `null` when its denominator is empty. In
particular, an empty verified frontier does not establish a measured zero
leakage rate or a candidate-to-blocking ratio.

Historical v1 graphs remain readable without changing their bytes. Their
recorded frontier and authority boundary describe the historical result, not
an independently verified current grant. The audit projection exposes the
recorded boundary separately and marks the effective source basis as
`not_established`; consumers must treat the historical frontier as candidate
material until the missing verifier is available.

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

Each bundle has one matching frontier or deferral record. An unverified selected
bundle is deferred with `facet_source_not_established`, and appears separately
as a candidate proposal. A budget can defer additional bundles for its own
reason. The data report records the unestablished source and binds the selection
and candidate proposals into its input digest. Its specifications remain usable
as candidate requirements. When a graph is supplied, obligation references
copied by a claim are retained separately as candidates rather than promoted
into requirement references. Claim support, source access, applicable law and
method validity still need their respective evidence owners.
