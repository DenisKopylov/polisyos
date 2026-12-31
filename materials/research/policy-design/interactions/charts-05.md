# Candidate research note: Spatial views should bind boundary, population and time

## Decision

Should PolicyOS use a choropleth as the primary way to compare policy applicability or effects across jurisdictions? Map-first selection makes localization fast but can make view and boundary choices read like outcomes. Evidence-first comparison keeps the table primary and uses a map for navigation. Choose the latter. Selecting a polygon may change the view, but cannot change claim scope or authority. Color is comparable only when areas share the measure, target population, denominator meaning, period, and supported boundary edition.

## Observed path in this checkout

`policy-engine/src/polisyos/runtime/quality/assurance_case.py::build_policy_design_jurisdiction_spine` projects Lex applicability evidence into jurisdiction rows. The validator requires identity, authority level, temporal validity, competence, and hierarchy. Unresolved fields produce typed blockers. A declared competence status does not promote verified status. The required row has no polygon geometry, boundary vintage, or population denominator, though extra fields can survive.

`policy-engine/src/polisyos/ir/analytics/context.py::ContextProfile` and `ir/analytics/transportability.py::TransportabilityResult` carry source/target context identities and transport status, not local geometry or denominator. `scientist/methods/causal/readiness.py::TransportabilityChecker.run` persists them for effect transport reasoning, not jurisdictional competence.

The inspected dashboard path is `apps/runtime-dashboard/src/features/runs/routes/tabs/CausalTab.tsx`. Its conditional-transport summary is candidate-only, shows profile/selection and member counts, and reports currentness as unknown. Its interpretation limit excludes legal applicability and eligibility. The graph rebuilds candidate edges from IDs and endpoints. `TransportOverlay` counts positive, negative, and unknown values without geography, and its status test supplies constructed edges. This is the closest inspected projection, not evidence of repository-wide map absence. A spatial binding and reader are `artifact_missing` and `bridge_missing`; the geographic surface and scope test are `surface_missing` and `semantic_test_missing`.

## What existing displays establish

CDC PLACES maps model-based county, place, tract, and ZCTA estimates from BRFSS, Census, and ACS inputs with 95% intervals. Its 2025 method aggregates block predictions. CDC omits areas under 50 adults and does not publish demographic subgroups at tract or ZCTA level. A shaded tract locates an overall estimate, not target subgroup need or reachable service users. [CDC PLACES methodology](https://www.cdc.gov/places/methodology/index.html) · [CDC PLACES data FAQs](https://www.cdc.gov/places/faqs/data-faqs/index.html)

The Opportunity Atlas “On Screen” scale changes with map extent, so panning can recolor an unchanged estimate. Its fixed national and selected-group scales and distribution view support stable comparison. [Opportunity Atlas user guide](https://opportunityinsights.org/wp-content/uploads/2024/07/Opportunity_Atlas_User_Guide_Modules_1_and_2.pdf)

The Census ACS API accepts explicit geography queries and offers five-year data to block groups. Census advises checking margins of error. TIGER/Line links statistical records by GEOID but does not determine jurisdictional authority or legal land descriptions. ONS allows custom areas and data downloads, while warning that it aggregates small areas on a best-fit basis. [Census ACS API](https://www.census.gov/programs-surveys/acs/data/data-via-api.html) · [ACS margin-of-error guidance](https://www.census.gov/help/topics/faq.do-i-need-to-consider-the-margins-of-error-when-comparing-acs-estimates.html) · [TIGER/Line technical documentation](https://www2.census.gov/geo/pdfs/maps-data/data/tiger/tgrshp2023/TGRSHP2023_TechDoc.pdf) · [ONS custom-area profile and method](https://www.ons.gov.uk/peoplepopulationandcommunity/populationandmigration/populationestimates/articles/buildacustomareaprofile/latest)

## A map can miss the actual decision

In 2019 Vervoerregio Amsterdam announced a trial extending bus 36 from 20:00 to midnight, routing it via Amerbos and BovenIJ Hospital. A district map saying “served” could remain unchanged while evening access changed. A polygon omits route, transfers, operating hours, and complete-trip feasibility. The announcement establishes intent, not realized access or causal effect. In 2026 the hospital reported that bus 36 would stop serving BovenIJ and new bus 39 would take its place. Showing the 2019 route as current revives stale service. [Vervoerregio Amsterdam, 15 March 2019](https://www.vervoerregio.nl/artikel/20190315-verbeteringen-voor-openbaar-vervoer-in-amsterdam-noo) · [BovenIJ, 27 March 2026](https://www.bovenij.nl/nieuws/vanaf-29-maart-nieuwe-buslijn-39-naar-het-bovenij)

## Proposed interaction and authority boundary

Show question type, jurisdiction, target population, measure, numerator/denominator, period, boundary release, and freshness together. Keep legal authority, statistical geometry, and service catchment distinct. Region selection is exploratory. If a boundary shifts, show both editions and “not comparable until crosswalked.” Missing or stale areas need a pattern and reason, never a zero-filled polygon. Do not interpolate area estimates into individual people or service catchments without an independently supported model. Show cross-border flows separately and state how people or trips are deduplicated.

Use one scale for comparisons. When period, denominator, boundary, or population differs, show separate rows with the mismatch reason. Keep an HTML table available without the map. Include area ID, authority status, boundary version, population basis, count/denominator, estimate and interval or margin of error, period, source, and missingness. Provide a named area list and keyboard-focusable regions. Pair color with text/patterns and respect reduced-motion settings.

The view can project evidence. It cannot authorize legal scope, turn candidate transport into a published effect, or prove that everyone inside a polygon can use a service.

## Distinguishing test

Use the bus-36 pilot as the test shape. Hold the region-wide average and jurisdiction record fixed. Give two origins the same area estimate and denominator, but a verified accessible BovenIJ trip after 20:00 to only one. The map must not imply equal access. Remove the dated service evidence or replace the route with the 2026 change. Old access becomes stale until a current route and schedule are bound. Pan/zoom must leave the region-wide result unchanged, and missing routes must not become zero access. The recommendation weakens if a current replay joins exact geometry, denominator, route, time, and authority and the map preserves every table decision.

**Pattern pass.** P03, P04, P05, P08, P10, P14, P19, P35, and P37 apply. The observed anti-pattern is jurisdiction/transport evidence without a matched geographic projection, alongside a candidate summary without geographic support. The target is an audience-readable projection bound to authority, geography, population, time, uncertainty, and status. Subgroup incidence remains a separate question from spatial identity and denominator validity.
