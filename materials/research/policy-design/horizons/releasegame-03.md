# Conservation bids respond to the selection rule

*Candidate research. FSA owns eligibility, scoring, acceptance, contracting, and payment. PolicyOS can model evidence and consequences but cannot run offers or award contracts.*

## Decision

Should a planner treat a CRP rent offer as a landowner’s private opportunity cost, or an accepted EBI score as proof of avoided crop production? Neither. Keep bids, FSA decisions, later land use, and latent reservation costs distinct. Compare a truthful-cost planner with a participation-sensitive estimate before claiming value per dollar.

## Signup 49 rule and observed selection

FSA scheduled General Signup 49 for Dec. 1, 2015 through Feb. 26, 2016 and required TERRA/COLS. The contemporaneous EBI sheet ranks offers on wildlife, water, erosion, enduring benefits, air quality, and cost. Cost is N6a plus N6b. N6a points were determined from actual offers after signup closed, and lower rent could earn more. N6b awarded up to 25 points for an offer below FSA’s maximum. The offered rent was therefore both a program cost and a competitive input. [FSA Notice CRP-797](https://www.fsa.usda.gov/Internet/FSA_Notice/crp_797.pdf) · [Signup 49 EBI fact sheet](https://dts.fsa.usda.gov/Assets/USDA-FSA-Public/usdafiles/FactSheets/archived-fact-sheets/crp_49th_GEP_EBI.pdf)

For this vintage the maximum per-acre rate approximated opportunity cost as county average dryland cash rent × field soil-productivity ratio × 1.10. It is an administrative benchmark, not an individual reservation rent. The national cutoff was 292. Of 26,279 offers, 81.6% were rejected and 18.4% accepted. County caps could impose a higher local bar; some below-cutoff offers later enrolled on appeal; and just under 6% of accepted offers failed to become contracts. USDA separately announced 411,000 acres accepted from more than 1.8 million acres offered, so offer rates and acreage rates must not be mixed. [USDA ERS EIB-276, pp. 4–7](https://www.ers.usda.gov/publications/109775) · [USDA’s Signup 49 results](https://content.govdelivery.com/accounts/USDAOC/bulletins/1476ff6)

A practical discriminator is a hypothetical 250-point offer. On the 545-point scale used for Signups 45 and 49, it cleared the 2013 cutoff of 209 by 41 points but missed Signup 49’s 292 cutoff by 42. Rejection rose from 13.0% to 81.6%, a 68.6-point increase and about 6.3 times the earlier rate. This compares competition across vintages, not a particular parcel’s fate.

## Participation and private costs

Kirwan, Lubowski, and Roberts estimated reservation rents from CRP bids in 1997–2003 signups. Their modeled premiums were 10–40% of payouts in Signups 20 and 26. Reservation rents were unobserved, with estimates based on alternative IV and Tobit specifications. Use 10–40% as a historical sensitivity range, with a zero-premium case, not a Signup 49 confidence interval. A bid can reflect private costs and strategic response to a public rule without implying misreporting. [Kirwan et al., American Journal of Agricultural Economics](https://doi.org/10.1111/j.1467-8276.2005.00813.x)

## Additionality and missing data

Rosenberg and Pratt’s original 2016 study used regression discontinuity at the EBI threshold. It estimates that a marginal CRP acre displaced 0.30 acre of cropland, 0.25 mixed forage, 0.32 grassland, 0.12 idle or fallow, and 0.01 timber. This is local to the selection margin, not a universal return for every offer. [Rosenberg and Pratt, American Journal of Agricultural Economics](https://doi.org/10.1111/ajae.12425)

The linked EIB-276 analysis reports 1.39 total acres potentially retired per $100 of annual rent for rejected offers that did not later enter Continuous CRP. Crop components sum to 0.23 wheat + 0.15 soybeans + 0.13 corn + 0.12 other crops = 0.63 crop acres. Thus $10,000 in annual payments corresponds to about 139 total acres and 63 crop acres in that estimate. Gross retirement and crop displacement differ. EIB-276 and the journal study share FSA records and overlapping authors, so they are related analyses, not independent replications.

Offer records have no denominator of eligible landowners who did not apply. The 18.4% acceptance rate is conditional on offers and cannot estimate nonentry. Missing CARD history cannot mean no crop use. EIB-276 linked about 1.48 million of 1.86 million offered acres. If a field has no usable before/after history, preserve its award status and mark additionality unavailable.

## Local path, recommendation, and falsifier

The closest inspected path is `policy-engine/src/polisyos/runtime/quality/program_composition.py::candidate_program_review`. It binds authored alternatives to source text and ordered lever membership. `CandidateProgramReview.authority_purpose` is `candidate_review_only`; `complete_options()` exposes bundles without selection. `generation_cycle.py` routes declared composition to review, and `test_live_compiler_keeps_extra_offered_lever_out_of_whole_bundles` checks unmatched actions stay unresolved. This path has no CRP offer rule, FSA award lifecycle, or CARD outcome consumer. For this mechanism it is `absent/unallocated` in the inspected path, not a repo-wide absence claim.

Reuse the candidate comparison for policy alternatives, then bind the exact signup rule, offer and maximum rate, EBI components, acres, FSA acceptance/appeal/withdrawal/contract events, and linked land-use years. Keep eligible nonapplicants unavailable without a complete eligible-parcel frame. A needs-only planner with truthful known costs remains a useful scenario; the offer-aware model is the recommendation because entry and bids respond to the mechanism.

A proposed semantic test, not run, replays identical offers at 291 and 292 under the 2016 rule, then separately applies a documented county cap or appeal. Removing one CARD year must leave FSA selection unchanged while downgrading crop displacement. A local producer-to-consumer chain for the rule, official decisions, and linked outcomes would falsify the scoped missing-link finding. Relevant patterns are P01/P02 for the missing bridge, P05/P15 for authority, P07/P08 for rule and time, P10/P18 for outcome adequacy, and P14 for shared evidence lineage.
