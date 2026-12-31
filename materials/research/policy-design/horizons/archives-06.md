# OS Product Archive fees and reuse rights need separate checks

*Candidate research. This note tests whether an OS archive source is worth acquiring for a policy decision.*

## Decision and prior scope

A county team must choose two neighborhoods for a winter safe-walking pilot and wants to compare annual map snapshots. `broker-05.md` already studies rights changes and downstream reuse. `broker-00.md` locates PolicyOS’s current source-rights path. `followup.md` and `interactions/agenda-00.md` give the value-of-information rule: acquire evidence when it can change an available action and its bounded benefit justifies marginal cost. This case adds public prices, account eligibility, and distinct internal, audit, and publication rights.

## Source terms

The [OS Features API](https://www.ordnancesurvey.co.uk/products/os-features-api) exposes OS MasterMap Topography Layer and annual snapshots through the OS Product Archive. The current [OS Data Hub plans FAQ](https://osdatahub.os.uk/support/plans?lang=en) lists £0.19 before VAT for a Premium OS Features API request returning up to 100 features. Premium Plan accounts receive up to £1,000 in free monthly premium API transactions, excluding OS Places. Requests count even when they return fewer features. This is an API transaction tariff, not a quote for a geographic download or the full analysis cost.

The Premium Plan is for OS Partners building a service for a third party. The FAQ says an organization using the data only for its internal operations is not an OS Partner. The Public Sector Plan gives approved PSGA members premium and API access without a per-request charge. A MasterMap product overview says area orders provide price estimates in an ordering system and a signed customer contract contains use terms. That 2023 guidance is not a current quote. [OS MasterMap overview v3.1, p. 2](https://www.ordnancesurvey.co.uk/documents/product-support/user-guide/osmm-topography-layer-overview-v3.1.pdf#page=2) and [p. 17](https://www.ordnancesurvey.co.uk/documents/product-support/user-guide/osmm-topography-layer-overview-v3.1.pdf#page=17)

[OS OpenData](https://www.ordnancesurvey.co.uk/products/open-data) is free under OGL and supports broad mapping and location analysis. Its detail is not automatically equivalent to the archived premium product, so suitability depends on the decision variable. Internal use, retention for audit, reproduction of underlying geometry, and publication of a derived dataset each need an applicable permission. For PSGA members, OS permits some public-task use, while publishing copies or extracts of MasterMap is outside the presumption-to-publish route. A qualifying derived dataset must be independent, released under OGL through data.gov.uk, and notified to OS. These PSGA terms do not establish a nonmember partner’s rights. [Public-sector guide](https://www.ordnancesurvey.co.uk/customers/public-sector/public-sector-licensing), [derived-data rules](https://www.ordnancesurvey.co.uk/customers/public-sector/public-sector-licensing/publish-derived-data), and [publication criteria](https://www.ordnancesurvey.co.uk/customers/public-sector/public-sector-licensing/publish-share-data/presumption-to-publish-criteria)

## Synthetic deadline and value test

Assume the internal policy lab is not a PSGA member, has 48 hours, no remaining monthly credit, a £100 incremental data budget, and a broad two-snapshot query for 600,000 features. These are scenario inputs, not OS facts. At 100 features per response, at least 6,000 requests are needed. The published eligible-plan tariff gives £1,140 before VAT. The amount exceeds the scenario budget. It is not the lab’s actual quote, since internal-only use is not eligible for that Premium Plan.

The archive can show changed mapped geometry. It does not establish current opening hours or whether a route and entrance are step-free. That is a bounded inference from the product description of physical geography. A field check can settle those facts before the deadline. The exact internal-use contract, any download quote, and permission for the proposed public audit map are unresolved. OS OpenData can screen neighborhoods under OGL while accessibility remains a declared limitation. The archive loses this decision because its extra detail cannot resolve the binding access fact, the relevant contract and public egress are unestablished, and the synthetic price exceeds the cap.

Record the API fee, any download or processing quote, internal-use permission, audit-reproduction permission, and derived-publication permission separately. A source digest identifies bytes. It grants no reproduction rights.

## Existing PolicyOS seam

In `fabric/catalog/data_requirement_adapter.py::_catalog_source_candidate_projection`, discovery is not claim evidence and budget status remains `not_established_at_catalog_boundary` (lines 500–515). `SourceAdmissionReadBudget` in `scientist/validation/source_admission_port.py` measures selected-CAS bytes and explicitly excludes external-source I/O (lines 31–48). `DecisionMonitoringCostAssessment` binds a pricing-basis reference, estimate, cap, and validity interval, but only for decision monitoring (`core/contracts/decision_validity.py`, lines 301–333 and 3639–3663). `DecisionValidityService.read_source_current_use` reads current admission. `SourceRetirementService._hold_grants` resolves lineage and checks current grant rights for effect, purpose, and audience before release (`runtime/http/services/source_retirement.py`, lines 357–390). This is real current-rights behavior. The inspected path does not establish a product quote or permission for this audit/publication purpose. A quote-to-use capability at this seam is `absent/unallocated`.

## Recommendation and discriminator

Reuse current admission and release checks. If a procurement record is added, an authorized account holder should bind the exact product, edition, tariff or quote, currency, remaining credit, valid time, account plan, purpose, audit retention, and output permission. Leave unknown terms as a typed limitation.

Compare archive-assisted and open-only recommendations where a historical route change could alter the neighborhood ranking. Negative control: remove step-free entrance evidence while keeping map geometry fixed. Neither source may promote an accessibility claim. Change only the requested audience from internal review to public map release and recheck rights. An OGL-only sibling should remain usable. No experiment was run.

Pattern pass: P05 separates payment, use rights, and policy authority. P13 requires acquisition value to justify cost. P03 asks what each reader may see. P10/P32 prevent a listing or candidate reference from acting as permission.

**Practical consequence.** Start with open data and acquire an archive edition only when it can change the named choice under a verified, affordable use scope.

**Disconfirming observation.** A signed contract already authorizing internal replay and the public audit map, plus a matched route case that changes the pilot choice within budget, reverses this recommendation.
