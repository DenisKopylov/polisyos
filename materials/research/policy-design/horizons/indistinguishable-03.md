# Individual Actual Cause Can Change Under Shared-Intervention-Preserving Refinement

## Decision and scope

Treat an HP actual-cause result as model-relative candidate evidence. Shared-variable interventional equivalence does not guarantee that an individual cause label survives a conservative structural-equation refinement. This is token-level actual causation under a named HP definition, distinct from graph identification (`modelcode-03`), causal resolution (`resolution-*`), and population estimands such as PN/PNS (`estimands-*`).

## Exact backup-path pair

Use the updated Halpern–Pearl 2005 definition, especially AC2(b) over witness subsets; do not silently substitute original AC2(b′) or modified AC2(am). Halpern’s formal stability construction gives the following one-step pair. M0 has binary exogenous U and equations A:=U, B:=U. M1 adds binary X:=U and refines B to U∧(A∨X). Fix context u1: U=1, so A=B=X=1. X is a normally active backup path whose suppression tests whether A matters.

All interventions on shared endogenous variables A and B preserve the same projected result. With do(A=a), B free, M0 gives B=1; M1 gives X=1 and B=1∧(a∨1)=1. With do(B=b), both give B=b and A=1. With do(A=a,B=b), both give (A,B)=(a,b). These exhaust assignments to every subset of shared endogenous variables. At U=0, natural B is 0 in both. Thus the pair preserves every old-variable counterfactual in either context.

In M0, A=1 is not a cause of B=1. AC1 holds, but with W empty, A←0 leaves B=1, so AC2(a) fails. The only alternative W is {B}; setting B=0 makes AC2(a) pass, but AC2(b) fails when that witness value is retained while A returns to 1. No witness exists. In M1, A=1 is a cause: W={X}, w=0, A′=0 gives B=0 (AC2(a)); restoring A=1 gives B=1 whether X stays 0 or returns to its actual 1 (AC2(b)); AC1 and singleton AC3 hold. The abnormal counterfactual X=0 changes the verdict. Halpern gives a normality restriction under which non-causation is stable when added variables respect their equations; that restriction narrows eligible witness worlds and is not supplied by intervention equivalence.

## Distinguishing evidence and controls

Observing X=1 is insufficient. M0 can add a recorded, epiphenomenal X:=U while retaining B:=U. The discriminator is process evidence plus independently feasible control: at U=1, do(A=0,X=0) yields B=0 in M1 and B=1 in that M0 extension. If X is only a readout of U and cannot be independently changed, the witness is not a feasible policy intervention; permitted A/B actions cannot distinguish these models. Feasibility must be established from the process or institution, not asserted by the model author.

Negative control: keep the same observed X:=U but leave B:=U. Natural observations and shared-variable interventions still match M1, while changing X has no effect. This stops a process label or correlation from standing in for a verified mechanism. The partial invariant is exact: effects under every shared intervention agree, but the individual HP verdict does not. Whether the abnormal contingency counts, whether cause entails responsibility, and whether a public claim may use it are semantic or institutional judgments beyond the equations.

## PolicyOS fit and closure

The nearest producer is `policy-engine/src/polisyos/foundry/methods/catalog/causal/actual_causality.py::HPActualCauseMethod`. It is registered and emits `hp_result` using the strict `ir.analytics.actual_causality.HPResult` DTO. I found no runtime/scientist consumer of `hp_result`; the PN/PNS route through `causal_engine/sensitivity.py` is a separate population consumer. Static inspection shows contingency values come from context (missing entries default to 0) and the method checks outcome change without AC2(b)’s subset checks. Its “updated 2016” label therefore does not establish its HP variant. No tests were run for this research note.

Reuse the producer only as candidate output bound to model revision, context/evidence, exact HP variant, process observation, witness, and independently sourced feasible-intervention set. A consumer should expose model-relative results and degrade to “not established” when process or feasibility evidence is missing; an HP flag alone cannot authorize responsibility or publication. Pattern pass: P01/P02 identify the missing bridge and consumer; P05/P15 keep candidate cause from becoming authority; P10/P29/P37 require semantic discrimination and recomputed or independently reconciled gate predicates. Current states: `implemented_but_not_orchestrated`, `consumer_missing`, `surface_missing`, `verification_missing`, `semantic_test_missing`.

Falsifier: for a named scope, this recommendation is falsified if a content-bound authoritative process model, verified feasible-intervention set, and declared HP variant yield the same cause verdict across every admissible conservative refinement. A feasible shared-variable intervention with unequal projections instead falsifies this pair’s equivalence premise.

## Primary sources examined

- Halpern & Pearl, “Causes and Explanations: A Structural-Model Approach” (2005), [author PDF](https://www.cs.cornell.edu/home/halpern/papers/actcaus.pdf): formal HP conditions, not empirical validation.
- Halpern, “Appropriate Causal Models and the Stability of Causation” (2015/2018), [arXiv PDF](https://arxiv.org/pdf/1412.3518): conservative-extension construction and normality boundary; formal SCM example.
- Halpern, “A Modification of the Halpern-Pearl Definition of Causality” (IJCAI 2015), [proceedings](https://ijcai.org/proceedings/2015/427): updated AC2(b) versus modified AC2(am).
- Halpern & Hitchcock, “Actual Causation and the Art of Modeling” (2010), [author PDF](https://www.cs.cornell.edu/home/halpern/papers/festschrift.pdf): model and process choices, including preemption; does not identify this domain’s mechanism.
