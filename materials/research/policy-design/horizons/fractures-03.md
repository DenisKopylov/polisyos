# Package search without transferable utility: Colorado River post-2026 alternatives

**Candidate research. Decision:** use PolicyOS to preserve a non-dominated set of packages and their unresolved acceptance evidence, then let authorized institutions decide. Do not let one weighted score stand in for several parties’ non-compensable floors or signatures.

## Record and decision boundary

The March 2024 Upper Division States submission asked Reclamation to evaluate its combined-storage trigger and Lower Basin reductions. Potential upstream releases and compensated voluntary conservation were separate activities outside the federal action. The signatories reserved their legal rights. [Upper Division States’ alternative, March 5, 2024](https://www.usbr.gov/ColoradoRiverBasin/documents/post2026/alternatives/2024-03-05_UDS_Alternative_Submittal_508.pdf)

The March 6 Lower Division States letter said the seven states had no consensus alternative. Its package coupled system-content triggers, shortage-sharing, releases and storage. It modeled Mexican participation for impact analysis but reserved actual participation to a separate International Boundary and Water Commission process. The letter calls its elements interdependent. This state proposal is not Mexico’s consent or a complete acceptability record. [Lower Division States’ alternative, March 6, 2024](https://www.usbr.gov/ColoradoRiverBasin/documents/post2026/alternatives/2024-03-06_Lower_Basin_Alternative_Letter_Submittal_508.pdf)

Reclamation’s January 2025 Basin Hybrid shows package invention combining both state proposals and tribal input. Developed after analysis and coordination with submitters, it was intended to support discussion and agreement. Some elements require added federal authority or implementation agreements. It remains an analytic candidate. [Reclamation Alternatives Report, §7.7, January 17, 2025](https://www.usbr.gov/ColoradoRiverBasin/documents/post2026/alternatives/Post-2026_Alternatives_Report_20250117_508.pdf#page=29)

The August 2026 Record of Decision says the states had not agreed. It adopts the 2027–2036 Decision Framework and provides for separate final agency actions. A separate August 2026 act issues 2027–2028 Operating Guidelines for those years. Their effective period requires the Secretary’s execution and necessary implementing and parallel agreements; absent those agreements, §§5.2–5.4 specify a federal fallback. The ROD is the live framework, and the Guidelines plus their fallback define the outside-option path. This record does not establish which implementing agreements have been executed. The old NEPA “No Action” model branch is not that baseline. [ROD, §§1–2](https://www.usbr.gov/ColoradoRiverBasin/post2026/decision-doc/P26_RecordofDecision_Final.pdf) · [2027–2028 Operating Guidelines, §§1 and 3](https://www.usbr.gov/ColoradoRiverBasin/post2026/decision-doc/2027-2028OperatingGuidelines_Final.pdf#page=3) · [Reclamation decision documents](https://www.usbr.gov/ColoradoRiverBasin/post2026/decision-doc/index.html)

**Finding:** no jointly acceptable package is verified. This is an evidence gap, not proof none exists. Proposals, analytic alternatives, outside options, agreements and legal constraints require distinct status. A law constrains feasibility. The competent institution establishes its agreement.

## Comparison method and scale check

A weighted aggregate needs cardinal utilities and an authorized basis for inter-party weights. Pareto filtering needs no cross-party scale, yet cannot establish acceptance or authority.

A typed acceptable-set query binds each floor to its party, issuer, authority, version and package clauses. Record acceptance as confirmed, declined or unknown. Test legal constraints and joint feasibility separately, then retain packages not worse for every party. Unknowns stay unresolved. Nondominance does not establish consent.

NegMAS v0.19.1 `pareto_frontier` returns utility tuples and candidate indices, with a sum-based default welfare sort. `nash_points` multiplies gains over reserved values, defaulting to zero when utility functions are omitted. The matching test checks mechanism and global frontiers on generated utility tables. Critically, `pareto_frontier` skips outcomes when a utility is non-finite or raises. Keep unresolved acceptance outside numeric inputs and use a separate set of known tuples. The code cannot establish floors, law or consent. [NegMAS `pareto_frontier`](https://github.com/yasserfarouk/negmas/blob/v0.19.1/src/negmas/preferences/ops.py#L3401-L3431) · [`nash_points`](https://github.com/yasserfarouk/negmas/blob/v0.19.1/src/negmas/preferences/ops.py#L2251-L2276) · [matching frontier test](https://github.com/yasserfarouk/negmas/blob/v0.19.1/tests/core/test_preferences.py#L351-L394)

The following scores are invented for a scale check, not Colorado River estimates. U and L are toy parties. The only declared floor is L ≥ 5.

| Toy package | U score | L score | L floor | Authorized consent |
| --- | ---: | ---: | --- | --- |
| A | 8 | 4 | fails | unknown |
| B | 6 | 7 | passes | unknown |

With raw equal weights, B scores 13 against A’s 12. Rescale L’s utility by 0.1 and its floor by the same factor. L’s ordering and floor verdict stay fixed, while A scores 8.4 and B scores 6.7. The aggregate winner flips. Ordinally, A and B remain incomparable because their preferences run in opposite directions. Even B has only passed one toy floor; U’s floor and both signatures remain unknown.

## Existing PolicyOS owner and falsifier

`PolicyPortfolio.assess_combination` and `total_benefit` in `policy-engine/src/polisyos/ir/loading/portfolio.py:783,818` check declared constraints and a scalar basis. `PortfolioSearchSpace` and `PortfolioSweep.run` in `policy-engine/src/polisyos/scientist/methods/search/portfolio.py:663,991` enumerate or score combinations; native sweep production, persistence and readback are in `policy-engine/src/polisyos/runtime/quality/native_package_sweep.py:597,780,842`.

`CandidatePortfolioArtifact` declares `candidate_comparison_only`. `execute_joint_portfolio_comparison` persists results, `read_joint_portfolio_comparison` recomputes them, and `read_policy_package_with_portfolio` consumes them at `policy-engine/src/polisyos/runtime/quality/design_search_portfolio.py:1794,2170,2191` and `policy-engine/src/polisyos/runtime/quality/policy_package.py:1433`. The integration test source asserts a removed resource plan leaves status `not_established` and candidate `limited`; increased declared capacity yields `fit` while the candidate stays limited. This path does not model party acceptance. That bridge is `absent/unallocated` here, not a repo-wide absence claim.

Reuse joint simulation and portfolio replay for package consequences. Add version-bound party floors and acceptance evidence at composition. A proposed falsifier reruns the scale example after positive monotone rescaling and removes a floor or signer record. The Pareto set and floor verdict must stay invariant; removal must leave acceptance unestablished. A current signed agreement binding required parties, clauses and law would disconfirm the finding. This experiment was not run.

**Pattern pass:** P04/P05, P10/P17, P20/P22 and P25. **Practical consequence:** let the system invent packages while exposing every unresolved floor, constraint and signature. **Disconfirming observation:** a current competent-signatory agreement with its legal implementation path would establish acceptance.
