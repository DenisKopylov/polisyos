# Policy Grammar (`polisyos.policy_grammar`)

`policy_grammar` owns the W6.A universal policy grammar compiler. It turns
policy intent plus an authority profile and concept-spine refs into a
compilation-only `UniversalPolicyDesignCase`.

## Boundary

- Consumes existing Trinity and governance vocabulary: `ProblemFrame`,
  `PolicySpec`, `PolicyCandidateSchema`, IR outcome channels, policy-layer
  authority levels, observation identification modes, temporal-policy patterns,
  deterministic constraint critic risks, and challenge-factory risk classes.
- Produces typed facets only; it does not call Lex, Fabric, Foundry, Scholar, or
  runtime producer adapters.
- Preserves P15 by treating LLM-sourced profiles as `candidate_unverified`; they
  may expose candidate facets but cannot satisfy legal, data, method, closeout,
  or publication authority slots.
- A supplied authority profile is a request, not independent evidence. When it
  names a protected purpose, the producer retains the requested profile for
  provenance but withholds that purpose from the new case's envelope and audit
  surface, records it in `may_not_use_for`, and emits a typed limitation.
  Candidate compilation and diagnostics can continue; a grammar case alone
  cannot establish protected authority, including when scope looks unambiguous.
- Linked programs using this narrowed binding carry program schema v2. Historical
  v1 programs remain readable from their original bytes and are reconciled under
  their recorded rule. Their old protected-authority statement is historical;
  readback marks its current status `not_established` and consumers must not
  treat the old statement as a present grant.
- `MechanismFacetCandidate` preserves open source and value references as
  candidates. An absent compatible instrument or delivery remains unknown;
  other components may still be visible in a partial candidate case.

## Where To Start

- `compiler.py` - deterministic W6.A producer.
- `schema.py` - intent and concept-spine input contracts.
- `facets.py` - controlled facet derivation and reuse evidence.
- `consumer.py` - downstream fail-closed readers.
- `artifacts.py` - CAS persistence for compiled cases.

## Direct exclusions

A direct exclusion keeps its original wording and offsets within one source
field. If the compiler cannot bind it to the action, population and period, it
blocks obligation generation, including for structured proposals. The controlled
Russian rule recognizes the genitive singular and plural of subsidy and credit
after the preposition meaning “without”. It has no positive inference rule.
A matching exclusion does not establish the scope of a legal prohibition.

## Target scope

A single explicit intervention uses the same component-local inputs as a joint
policy. A declared region must resolve to one supported geographic category.
Empty, opaque or conflicting identifiers leave a blocker with the declarations
and the next check. The authority level describes the issuer. It cannot fill
an absent territory. Text-only compilation can propose a geographic category
from a controlled word, with no authority to validate it.

Renting and satisfying an income test are distinct predicates. A service for
renters keeps its instrument and categorical target. A declaration of
`low_income_renters` additionally requires means testing. The source intervention
and any predicted effects remain proposals until verified by their owners.
