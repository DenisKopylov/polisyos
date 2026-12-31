# Bounded multi-core diagnosis should produce full repair candidates

*Candidate research.* **Decision:** extend the existing legal amendment and portfolio paths with bounded diagnosis of multiple independent conflicts, then turn each minimal correction set into versioned positive plan patches and recheck the complete candidate. Report completeness only over the frozen search scope.

## Current path

In `policy-engine/src/polisyos/runtime/quality/legal_amendment_search.py`, `LegalAmendmentSearchRequest:161` freezes the menu. `_symbolic_menu_summary:741` counts every dependency-valid plan. `_plans:823` stores a deterministic budgeted prefix, full count, and digest. `execute_legal_amendment_search:1370` replays project edits through Foundry and persists. `read_legal_amendment_search:1427` reopens inputs and recomputes. `policy-engine/tests/integration/runtime_quality/test_legal_amendment_search.py::test_plan_window_bounds_materialization_and_records_dependency_remainder:480` and `::test_selected_legal_paths_match_independent_oracle_and_cutoff:796` exercise bounds and replay. This handles supplied positive patches but has no multiple-core producer or derived repair menu, so conflict-to-patch is `absent/unallocated` here.

`policy-engine/src/polisyos/runtime/quality/design_search_portfolio.py::_portfolio_frontier:1612` requires complete measurements for actual joint trials. `read_design_search_portfolio:1772` reopens them and recomputes the frontier. Reuse this replay path. Unlike `simworld-04.md`’s triple core and `operability-07.md`’s one reschedule, two overlapping cores here produce competing full corrections.

## Two search approaches

A first-core repair is fast and can safely repeat if it rechecks the full plan after every patch. A single seeded branch can hide other feasible repairs, and a repair of one core can leave another independent core blocking the design.

Bounded multiple-core diagnosis enumerates MUSes in a fixed assumption set, then uses hitting sets to propose correction sets. MARCO reports exact completion only after exhausting its subset map. MCSes are subset-minimal relaxations dual to MUSes, though enumeration can time out. ([MARCO, CPAIOR 2013](https://markliffiton.com/publications/cpaior13_liffiton_MARCO.pdf), [On Computing Minimal Correction Subsets, IJCAI 2013](https://ijcai.org/proceedings/2013/98))

PySAT `Hitman` exposes `get()`, `hit(core)`, and `block(set)`. `sorted` uses RC2 for size-ordered results, while `lbx` yields subset-minimal sets in arbitrary order. Its matching test checks every supplied set is hit and no member is redundant. That proves mathematical minimality, not legal or institutional acceptance. ([PySAT Hitman 1.9.dev28](https://pysathq.github.io/docs/html/api/examples/hitman.html), [PySAT `test_hitman.py`](https://github.com/pysathq/pysat/blob/master/tests/test_hitman.py#L19-L33))

## Exact case and proposed mapping

Assume a synthetic public service plan with a money ceiling of 10 units and one accessible van at 18:00. A costs 6 and requires that slot. B costs 5 and uses no van. C costs 0 and also requires that slot. D uses neither constrained resource. The whole candidate fails in two independently minimal sets: `{A, B, ceiling}` because 6 + 5 exceeds 10, and `{A, C, van-capacity}` because two required trips exceed capacity one. With the frozen assumption set, the minimal hitting sets are `{A}`, `{B,C}`, `{B,V}`, `{F,C}`, and `{F,V}`, where F names the existing funding ceiling and V the existing van-capacity rule. A hitting set names assumptions to revise, pending replay.

Map each set to positive patch versions: A-v2 moves A to 17:00 at cost 5, B-v2 reduces B to 3, C-v2 moves C to 19:00, F-v2 or F-v3 raises the ceiling to 11 or 12, and V-v2 adds a second van for 1 unit. By the toy arithmetic, these repairs restore feasibility:

| Correction set and patch | Money change | Delivery burden | Required actor evidence |
| --- | ---: | ---: | --- |
| `{A}` → A-v2 | 1 unit saved | 2 staff-hours/week | A’s service owner and affected riders |
| `{B,C}` → B-v2 + C-v2 | 2 units saved | 4 staff-hours/week | B’s owner and C’s rider group |
| `{B,V}` → B-v2 + V-v2 | 1 unit saved | 5 staff-hours/week | B’s owner and the fleet authority |
| `{F,C}` → F-v2(11) + C-v2 | no spend change, ceiling +1 | 3 staff-hours/week | budget authority and C’s rider group |
| `{F,V}` → F-v3(12) + V-v2 | 1 unit added, ceiling +2 | 5 staff-hours/week | budget authority and fleet authority |

Illustrative consent remains `unknown`. Inclusion-minimality is set inclusion, separate from cost, burden, and assent. Preserve patch before-images, rules and effective dates, provenance, dependencies, units, owners, and approval state. PolicyOS compares candidates while institutions retain enactment and service commitments. The 2021–2027 EU budget illustrates rival requests and separate consent: Parliament’s July resolution rejected the leaders’ compromise and its October proposal sought €39bn of programme reinforcements. A November Council Presidency deal set out €15bn within agreed ceilings. The final MFF regulation required Parliament’s consent. ([European Parliament resolution, 23 July 2020](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX%3A52020IP0206), [Parliament’s €39bn proposal](https://www.europarl.europa.eu/news/en/press-room/20201014IPR89323/parliament-s-proposal-to-reinforce-flagship-programmes-is-worth-39-billion-euros), [Council Presidency agreement, 10 November 2020](https://www.consilium.europa.eu/en/press/press-releases/2020/11/10/next-multiannual-financial-framework-and-recovery-package-council-presidency-reaches-political-agreement-with-the-european-parliament/), [MFF Regulation 2020/2093](https://eur-lex.europa.eu/eli/reg/2020/2093/oj?locale=en))

Positive patches can change feasibility outside old cores. A cheaper B-v3 that adds an 18:00 van demand creates a new conflict with A. Recompute the full model and native joint simulation before showing a repair as feasible. If the core or patch budget ends early, report a partial frontier and its retained scope. D is the negative control. Its result and bindings should stay stable under each patch.

**Pattern pass:** P01/P02, P04/P05, P07/P08, P10/P13, P20/P21/P22, P25, and P29/P32/P37/P38 apply. The target pattern reuses bounded menu replay and actual joint outputs while adding a conflict producer and patch-to-reader bridge. Acceptance is two minimal cores and five minimal hitting sets, followed by full feasibility replay for every positive patch and an unchanged D control. This proposed experiment was not run. **Practical consequence:** show the competing full repair candidates with money, burden, and actor acceptance separately. **Disconfirming observation:** an existing consumer already derives multiple independent minimal conflicts, binds them to versioned positive patches, and replays each complete patch against live constraints.
