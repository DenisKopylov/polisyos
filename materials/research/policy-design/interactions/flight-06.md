# Inspecting Monitoring Signals Without Promoting Them

## Decision

Extend existing monitoring and evidence paths into a two contour workbench. Keep exploratory candidates separate from current claim evidence and join them through explicit refs. Give the owner one visible action, “Choose evidence step,” routing to acquisition, investigation, or claim revalidation. A candidate remains candidate until a separate producer and verifier support a claim change.

## Confirmed paths

`runtime/quality/exploratory_monitoring.py` registers finite preregistered families with fixed windows, paired denominators, and a versioned Bonferroni rule. `execute_exploratory_monitoring` persists receipts; `read_exploratory_monitoring` replays signed history and exposes denominators, charged budget, p/q readings, and candidates. O2 opening is candidate-only and forbids posterior and operative world writes. `ExploratoryQuestionCaseSelectionOwner.resolve` and `job_nl_admission.py` consume selections through authenticated `POST /api/v1/control/runs/nl`; `test_o2_selection_opens_candidate_through_served_nl_run` is the integration witness. This admits candidate cases, not a dashboard workbench.

`runtime/quality/ddm_monitoring.py` validates shift, degradation, readiness, incident, and root-cause groups. Events bind claims, evidence lines, downstream status, and runtime evidence. Incidents require an explicit root-cause event link. It validates records rather than detecting anomalies.

`runtime/http/services/control/decision_monitoring_source.py` binds fresh reads to packet, contract, consent, cost, recipient, scope, sources, metrics, and time. `run_lifecycle.py:_process_decision_monitoring_control_job` rechecks the job and validates the receipt. Metering stays `consumer_asserted`, so provider billing is not independently established.

`runtime/http/services/control/observation_lifecycle.py:ObservationLifecycleService` and `runtime/http/routes/observation_lifecycle.py` expose scoped read, revise, recheck, and advance operations. Readback includes dated editions, source gaps, pending or settled work, and budget accounting. Generated dashboard types include these routes, but no lifecycle consumer appeared in the inspected feature and hook code. `RunFeedbackPanel` shows a manual feedback read with time, status, consent, subscription, and next review. It has no candidate-to-claim or episode view.

## External practice

WHO’s 2025 report separates raw signals, assessed potential signals, triaged threats, verification requests, and substantiated events. It reports about 4.2 million raw signals, 10,906 potential signals, 1,203 threat signals, 255 verification requests, and 401 assessed acute events. Detection and verification remain distinct. [WHO, Public health intelligence activities in 2025](https://www.who.int/publications/journals/weekly-epidemiological-record/wer101-49/)

CDC describes how per-stream thresholds inflate alerts as streams multiply. Family error and FDR methods address that multiplicity, while a combined Simes result alone does not identify the anomalous stream. [CDC, Analytic Methods for Public Health Monitoring Tools for Multiple Data Streams](https://www.cdc.gov/mmwr/preview/mmwrhtml/su5401a11.htm) ECDC’s handbook says duplicate rules should be chosen in advance. Identical identifiers can remain ambiguous when onset dates differ, so a stated cutoff determines whether records share an episode. [ECDC, Data quality monitoring and surveillance system evaluation](https://www.ecdc.europa.eu/sites/default/files/media/en/publications/Publications/Data-quality-monitoring-surveillance-system-evaluation-Sept-2014.pdf)

Valeur et al. describe alert correlation as a multi-component process involving verification, context, impact, and prioritization. Performance depends on data and metadata, which cautions against a universal rank that hides grouping rationale. [Valeur et al., A Comprehensive Approach to Intrusion Detection Alert Correlation](https://sites.cs.ucsb.edu/~vigna/publications/2004_valeur_vigna_kruegel_kemmerer_TDSC_Correlation.pdf) W3C PROV-O distinguishes source entities, generating activities, derivations, and responsible agents. Keep these links with each signal and action. [W3C PROV-O](https://www.w3.org/TR/prov-o/)

## Workbench proposal

The exploratory contour shows preregistered family, population and measurement scope, look, denominator, rule, p/q, and candidate status. Sort by owner action due, consequence to a named claim, staleness, or missing coverage. q alone does not imply an effect. A ranked inbox speeds scanning. The two-contour workbench keeps denominators, subgroup coverage, and claim currentness in view, with rank as a sort inside discovery.

The claim contour shows claim version, source edition, rule version, observation and transaction times, provenance, subgroup coverage, conflicts, and currentness. Keep subgroups visible when a broader estimate looks favorable. Group only where an admitted key binds the same policy edition, population, measurement window, claim, and explicit incident or root-cause relation. Similar labels or nearby timestamps can suggest review but cannot merge evidence. Preserve every member under a group.

“Choose evidence step” offers three scoped actions. “Acquire evidence” creates the exact observation recheck and stays awaiting receipt until reconciliation. “Investigate candidate” uses the O2 handoff and stays candidate-only. “Revalidate claim” requests the existing validity/currentness path and leaves published status unchanged until evidence and verification complete. Preview target refs, scope, owner, time, and cost. Use no generic acknowledgement that closes an evidence obligation or edits policy.

## Mixed example and check

A candidate suggests improved average access. The all-population source is fresh, but the rural disability subgroup snapshot is stale with a gap. Another source reports missed return trips. Two events share a verified root-cause ID. A third subgroup signal has a different claim and no common key. Group only the linked pair. Keep the third separate, showing stale or unavailable evidence and the conflict. The owner can request a recheck or open investigation. The candidate cannot revise the published average.

Relevant patterns are P01/P02 for the bridge, P03 for the surface, P04 for mixed status, P05 for authority, P07/P08 for rule and time replay, P09 for warning ownership, P10 for semantic adequacy, and P14 for independence. The inspected combination is `bridge_missing` and `surface_missing`. Reuse existing refs and statuses before adding an engine.

A synthetic 120-row semantic test should retain all members in a shared-root-cause group, keep same-day rows with different keys separate, and preserve stale, unavailable, and conflicting subgroup evidence. Acquisition creates a recheck request. Investigation creates only a candidate handoff. Revalidation leaves claim status unchanged until verified readback. The candidate-only case is the negative control, with the published claim unchanged. Use keyboard-accessible expand/collapse with announced state, text as well as color, and static transitions under reduced motion. No runtime or operator test was run. Falsify the recommendation if grouping drops a conflict or an action changes authority without producer readback.
