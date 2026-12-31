# Election contexts require an exogeneity warrant

## Decision

Should an appointment or election context constrain causal orientation? One path trusts a declared status plus invariant-shift results; another requires source-bound evidence about how the context was assigned or triggered. Recommend the second for graph constraints, while keeping `declared` as a sensitivity branch. Legal authority to appoint or hold office is a separate claim. JCI makes its no-system-causes-context assumption optional and case-specific; its separate complete-randomized-context assumption rules out context-system confounding. A pre-measurement intervention protocol can support the first assumption, while treatment chosen after diagnosis does not. [Mooij, Magliacane, and Claassen, “Joint Causal Inference from Multiple Contexts,” §§3.4.2–3.4.3](https://www.cs.ru.nl/~tomc/docs/JMLR20-JCI.pdf#page=22).

The political feedback risk is plausible, not universal: Becher and Donnelly’s mediation analysis of 151 surveys in 18 countries finds retrospective economic evaluations mediate much of the measured macroeconomic-performance effect on incumbent votes. Its jurisdiction and outcome are bounded to that study. [Becher and Donnelly, *The Journal of Politics* (2013)](https://www.journals.uchicago.edu/doi/10.1017/S0022381613000959).

## Confirmed local path

`UnifiedDiscoveryData.domain_labels` is a row-aligned vector separate from numeric `data`; labels are not nodes in the graph. `discovery_pipeline.py::_extract_domain_labels` also accepts state metadata or parameters. `_maybe_run_regime_shift_discovery` passes those labels and `regime_context_exogeneity` (default `unverified`) to `invariance_tests.py::build_regime_shift_identification_certificate`. The latter emits `structural_only_consistent` only when a shift is detected, the structural witness is not rejected, the selection witness is rejected, and context status is `declared` or `design_based`. Both allow ICP graph contraction; only `design_based` is marked certified. The pipeline applies the action even when status is provisional.

The matching test `test_discovery_pipeline.py::test_unified_discovery_applies_regime_shift_orientations` starts with an ambiguous `X o-o Y` PAG and a frozen three-column `X,Z,Y` fixture. `X` shifts from mean 0 to 3 between `pre` and `post`, `Z` is noise, and `Y = 2X`; it expects an estimated parent `X` and one forced orientation. This is the actual positive graph-contraction fixture with an eligible observed predictor. A two-column `C,Y` table below illustrates context-direction ambiguity but cannot itself exercise this path, because the labels are separate from graph variables. The report carries a regime certificate and updated PAG; `latent_producers.py::_environment_input_from_report` reads its summary as a latent-separation diagnostic. I found no policy-effect or publication consumer on this route. It is an ICP-style grouped-regime extension, not JCI’s joint graph with explicit context nodes; ICP’s invariance result is conditional on its assumptions and does not establish how an election context arose. [Peters, Bühlmann, and Meinshausen (2016)](https://rss.onlinelibrary.wiley.com/doi/10.1111/rssb.12167).

## Exact witness

Let `C` be the new administration and `Y` the next-term service index. The pooled observed table has ten `(C=0,Y=0)` rows and ten `(C=1,Y=1)` rows.

- **Exogenous control:** a precommitted, logged lottery assigns `C ~ Bernoulli(1/2)` before the outcome window, and `Y := C`. Then `E[Y | do(C=1)] - E[Y | do(C=0)] = 1`.
- **Endogenous trigger:** prior dissatisfaction `S ~ Bernoulli(1/2)` is omitted from the fitted variables; voters set `C := S` and service persists as `Y := S`. The observed table is identical, but either intervention on `C` leaves `E[Y]=1/2`, so the effect is 0. With `S` omitted, it is a context-system confounder, violating JCI’s complete-randomized-context assumption. If measured as a prior state, `S -> C` also directly violates the no-system-causes-context assumption and establishes chronology.

## Recommendation and falsifier

Replay the local `X,Z,Y` fixture with numeric rows and `pre/post` labels frozen while perturbing only a source-bound exogeneity warrant. A precommitted lottery record may support the orientation if the statistical witnesses also pass. A source-bound record that turnover followed earlier service failure leaves it unresolved. If appointment evidence is valid but chronology is unavailable or postdated, preserve office authority while marking causal exogeneity unverified. Row permutation with label alignment and label renaming are negative controls; the authority record stays identical in both branches.

A string status is `consumer_asserted`; P37 requires a recomputed or independently reconciled deciding predicate. Pattern pass: P05 keeps graph diagnostics from becoming appointment or publication authority; P08 separates decision, measurement, outcome, and ingestion times; P10 requires the exact rival-model discriminator; P14 avoids counting dependent records twice; P37 blocks declared premises from acting as verified gates. This is candidate research, not a promotion decision. The paired replay and controls were not run. The recommendation is falsified if an existing consumer already resolves and independently checks assignment or chronology evidence before applying the orientation.

`pcalg` 2.7-12’s pinned `fci()` source exposes `jci` levels and `contextVars`; those assumptions are supplied by its caller, not evidence-verified by the function. [Versioned source](https://github.com/cran/pcalg/blob/2.7-12/R/fci.R#L74-L90). Its manual includes an executable JCI oracle example; following its eight-node `amat` and `V` definitions, the call is:

```r
indepTest <- pcalg::dsepAMTest
suffStat <- list(g = amat, verbose = FALSE)
fcijci.pag <- pcalg::fci(
  suffStat, indepTest, alpha = 0.5, labels = V,
  contextVars = c(1, 2, 3), jci = "123", selectionBias = FALSE
)
```

This is an executable software example over an oracle MAG, not empirical election evidence. [pcalg 2.7-12 manual, FCI-JCI example, p. 51](https://cran.r-project.org/web/packages/pcalg/pcalg.pdf#page=51). No tests or code execution were performed.
