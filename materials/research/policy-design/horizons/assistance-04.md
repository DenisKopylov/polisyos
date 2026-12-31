# Navigate nested policy exceptions without losing scope

## Decision

For nested policy exceptions, use a typed rule tree for branch meaning and MathML for formal mathematical subexpressions. Keep scope, status, and path visible while moving between overview and detail. Leave institutional judgments and grounds in plain language. Navigation is a reading aid, not legal validation.

## Confirmed PolicyOS path

The nearest supported path is `PolicyBrief → PolicyBundleView → PolicyBundleView.tsx`. `PolicyBrief` is strict, but its constraints, assumptions, and uncertainties are lists of strings. `build_policy_brief_from_dossier` projects only names of non-feasible constraints. It carries no nested operators or branch authority (`policy_design/output.py::PolicyBrief`, lines 140–163 and `build_policy_brief_from_dossier`, lines 2654–2674).

The HTTP reader reopens exact packet, bundle, and brief references and their manifest profiles. It keeps issue-time and current validity separate, then selects “check,” “review,” or “read” from current status and constraint or uncertainty notes. Its DTO has packet and bundle references but no rule version, node ID, parent path, or override provenance (`runtime/http/services/policy_bundle_view.py::read_policy_bundle_view`, lines 189–277). The dashboard renders findings as a bulleted list, without branch navigation or node citations (`features/artifacts/components/PolicyBundleView.tsx`, lines 169–229).

The prose summary chain is real. For nested exceptions in this path, the missing capability is a typed expression artifact and producer, a projection bridge, a branch-aware surface, and a semantic test. The labels are `artifact_missing`, `producer_missing`, `bridge_missing`, `surface_missing`, and `semantic_test_missing`. This inspection does not establish systemwide absence of another rule owner.

## What transfers from MathCAT

MathCAT offers overview and detail modes, sibling movement, “where am I,” backtracking, and copying the current node’s MathML. Its source keeps navigation history and node identity while applying `ZoomIn` and `ZoomOut`; the `zoom_in` test traverses a fraction into its exponent expression and then its base. That demonstrates navigation inside one structured expression, not scope preservation across policy versions or handoff ([MathCAT navigation guide](https://daisy.github.io/MathCAT/users.html), [navigation command reference](https://daisy.github.io/MathCAT/nav-commands.html), [navigation implementation](https://github.com/daisy/MathCAT/blob/main/src/navigate.rs#L534-L566), [matching test](https://github.com/daisy/MathCAT/blob/main/src/navigate.rs#L1144-L1158)). These links follow the repository’s `main` branch, not a pinned release.

The W3C MathML accessibility analysis says presentation and content markup are useful but incomplete, and notational ambiguity still needs author-provided context. The MathML 4 Working Draft of 22 October 2026 describes structured expression trees as useful to assistive technology, but is still on the Recommendation track. This supports MathML for a numeric expression such as `income ≤ 24,000`, not as the authority model for institutional judgment ([W3C MathML Accessibility Gap Analysis](https://w3c.github.io/mathml-docs/gap-analysis/), [MathML 4 Working Draft, C.1–C.3](https://www.w3.org/TR/2026/WD-mathml4-20261022/)).

A 2016 study abstract reports similar comprehension rates for NVDA plus MathPlayer speech and navigation versus participants’ preferred braille or large-print modality for math problems. The visible abstract omits the sample size, and the result does not establish policy-scope comprehension ([Soiffer, 2016, Springer](https://link.springer.com/chapter/10.1007/978-3-319-41264-1_8)). The WAI-ARIA tree example permits either moving focus to loaded content or keeping it on the active tree node. Start with focus retained for sibling comparison, and let “open explanation” move focus to the matching heading ([WAI-ARIA APG navigation tree example](https://www.w3.org/WAI/ARIA/apg/patterns/treeview/examples/treeview-navigation/)).

## Proposed rule view

Represent `all`, `any`, `complement`, `exception_branch`, and `override` as distinct node kinds. Keep evaluation status separate from operator meaning. Bind each node to stable ID, parent, rule version, jurisdiction/population, valid time, evidence references, provenance, and authority purpose. An LLM may draft labels, but cannot create or validate an override.

Toy rule: “in District K and income ≤ $24,000” is the default. A signed emergency waiver may override only the residency predicate in District K during its validity interval. A known non-resident is the complement of “resident”; that does not make the person eligible. An override is a precedence relation, not Boolean negation. A missing residency record is unknown, not “non-resident.” If residency and waiver status are unavailable, show “not established,” not the complement branch or an inferred override. Keep the income test visible as a separate child.

Show breadcrumbs such as “District K → default → residency → emergency waiver,” with packet reference and digest, rule version, jurisdiction, population, audience, current or historical status, and evaluation time. Zooming changes the selected node only. A copied or handed-off link binds packet ID, manifest profile, rule version, and node ID. If the recipient lacks access or the node is absent in that version, say so and offer the source record; never silently rebind. Use text and screen-reader labels, visible focus, standard keyboard tree behavior, and no animated zoom.

## Pattern pass and falsifier

P03 warns that internal detail can disappear from the surface. P04 requires branch status to compose with validity and readiness. P05 and P15 protect authority from a reading projection or drafted prose. P07 requires rule-versioned replay. P10 requires semantic discrimination, not tree shape.

A distinguishing fixture compares verified resident, verified non-resident, and unknown residency with waiver absent, valid, wrong-jurisdiction, and unavailable. Removing waiver issuer or scope binding must remove override status. Changing known non-resident to unknown must change the complement result to “not established.” As a negative control, changing zoom mode or copying the branch must leave decision status and original rule bytes unchanged. The recommendation is falsified if a canonical consumer already binds and reads these rule nodes, or if the hybrid view increases branch or authority confusion against text-only. No product tests or user trials were run. Prototype only after a canonical producer emits versioned, authority-scoped nodes.
