# Separate policy declarations from read evidence in the intervention card

*Candidate research for a mounted artifact reader. This note grants no authority.*

## Decision

Show only the state present in the selected policy record. Label the enabled flag as a policy-specification state and keep its schedule in declared model-step units. Add a read-evidence row only when a bound read record is supplied. Until then, say “Execution evidence is not established in this view.”

## Confirmed path and gap

`ArtifactInspectorPage.tsx:1038–1043` passes the resolved artifact preview and kind to `renderArtifactViewer`. `ArtifactViewerRegistry.tsx:819–827` routes `ir.trinity_bundle` to `TrinityCard`, which passes each intervention into the detail (`TrinityCard.tsx:176–183`).

`trinity.ts:195–212` maps intervention ID, kind, target, schedule, enabled, priority, and parameters into `TrinityIntervention`. `InterventionDetail.tsx:34–53` displays those declaration fields. `policy_spec.py:80–104` defines `InterventionSpec` as an authored policy action and the flag as active within that policy. `schedule.py:11–25` defines a step-indexed schedule. Model time semantics sit elsewhere in the three-column Trinity card. This detail input has no execution event, access result, read source, current step, observation time, or receipt time. Here `enabled=true` means enabled in the specification.

`ir/trinity/contracts.py:19–33` defines the canonical bundle as a problem, policy, and model triple. Execution evidence is not established by that contract or in this view. The built-access chain is incomplete at this seam: `producer_missing`, `artifact_missing`, `bridge_missing`, `consumer_missing`, `verification_missing`, and `semantic_test_missing`. This scoped finding does not establish that no such evidence exists anywhere in PolicyOS.

## Research and transfer limits

The London Charter recommends choosing visualisation for its purpose, evaluating sources, and stating whether an image represents an existing state, evidence-based restoration, or hypothetical reconstruction, with its factual uncertainty. Its documentation principle includes provenance and the reasoning that connects sources to results ([Principle 2](https://www.london-charter.org/aims-and-methods.html), [Principle 3](https://www.london-charter.org/research-sources.html), [Principle 4](https://www.london-charter.org/documentation.html)). Historic England’s archive preserves a digital reconstruction exported from a textured SketchUp model, titled as how St Augustine’s Abbey might have looked if a building project had been completed ([IC091/028](https://historicengland.org.uk/images-books/photos/item/IC091/028)).

Rome Reborn is an executed-model example where polish can exceed evidence. Its 2009 paper separates roughly 250 Class I buildings, accurately known in position, identity, and design, from more than 6,700 Class II buildings known only in general type and location. Procedural detail made Class II visually rich without comparable confidence. Version 2.0 alpha remained under archaeological review in May 2009. The University of Virginia records Rome Reborn 1.0’s 2007 public presentation as a model of Rome in 320 CE with about 7,000 buildings ([Dylla et al., Rome Reborn 2.0](https://proceedings.caaconference.org/files/2009/09_Dylla_et_al_CAA2009.pdf#page=1), [IATH launch record](https://iath.virginia.edu/news/iath_romereborn_news.html)).

These heritage sources concern reconstructed sites and spatial evidence. The intervention DTO has no geometry or observed-access payload, so these models do not license a map or site image here. I read Charter Principles 2–4, the Rome Reborn paper’s model classes and review note, the UVA launch record, and Historic England’s archive metadata. W3C’s keyboard criterion supports native keyboard operation. Its interaction-animation criterion supports omitting motion or honoring reduced-motion preferences ([SC 2.1.1](https://www.w3.org/WAI/WCAG22/Understanding/keyboard), [SC 2.3.3](https://www.w3.org/WAI/WCAG22/Understanding/animation-from-interactions)).

## Proposed interaction and discriminator

Keep a compact outlined intervention card using the existing border, radius, and padding. Put “Policy specification” first, then ID, kind, target, and schedule. Render “Enabled in specification,” “Disabled in specification,” or “Not specified.” Place the model-step unit beside the schedule when supplied. Otherwise show the numeric range without a unit or calendar date.

If a separate read record is bound, place it immediately below under “Read evidence.” Use a ruled record with its exact source reference, producer or issuer, observed and received times, result, and limitation. Keep the intervention ID visible across both rows. With no bound record, show only the sentence about this view. No map, fabricated observation, or new action control is needed. Retain native `details` and `summary`, text labels for all states, and reading order from specification to evidence. No motion is needed.

The cheaper option keeps current labels and raw schedule. It costs less, but `enabled` can read as deployment. Recommend the explicit prefix, adjacent unit, and view-scoped evidence status. Defer a paired record until a real source and bridge arrive.

Use a proposed semantic fixture with `intervention_id=service_window`, `enabled=true`, `start_step=12`, `end_step=20`, model time semantics `month, 24 steps`, and no readback record. Expect “Enabled in specification,” “steps 12–20 · month,” and “Execution evidence is not established in this view.” The negative control changes only `enabled` to `false`. Only the declaration label changes. Schedule and evidence status stay identical. A second control removes the time unit and must preserve raw bounds without inventing one. Replay through `ArtifactInspectorPage`, then inspect keyboard and screen-reader order. These proposed checks were not run. The recommendation is falsified if this reader already receives a content-bound read record and current-step value with verified provenance, or if source-qualified wording still leads readers to infer actual access.

## Pattern pass

Prior `visualcraft-00` covers hierarchy, `visualcraft-06` aligned quantities, and `worldview-01` static comparisons and stable labels. `../interactions/charts-08.md` covers simulated horizons and run status. This case stays with policy flags and model-step schedules.

P03 asks whether the visible surface carries the qualification. P04 keeps the existing three states without a new status. P05 keeps the preview descriptive. P08 separates model steps from observation and receipt time. P10 requires the mixed semantic probe. P37 requires a source-backed read predicate. P38 warns that `enabled` is only a proxy for built access. P01/P02 apply if a read-evidence capability is added later. The available evidence does not establish built access in this feature.
