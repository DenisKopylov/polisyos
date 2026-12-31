# The 2009 DTV delay kept local analog exit dates open

## Decision

Should a station continue analog service through June 12 when early exit remains possible? Recommend a shared legal end date with scoped early exits only when the station and market demonstrate how affected viewers keep service and receive help. A legal date does not establish receiver readiness. FCC guidance distinguished analog-only antenna reception, which needed a converter after full-power analog ended, from cable and satellite service. A digital-ready household is a useful control only with a verified receiver and post-transition signal contour. Check cable or satellite service separately. [FCC, FCC 09-11](https://docs.fcc.gov/public/attachments/FCC-09-11A1.pdf)

## Confirmed record and limits

The DTV Delay Act was signed February 11, six days before the February 17 deadline. It moved full-power analog termination to June 12, extended the coupon request window to July 31, allowed replacement coupons, and preserved early termination under FCC requirements. Coupon changes were conditioned on additional budget authority. [DTV Delay Act, Pub. L. 111-4](https://www.govinfo.gov/content/pkg/PLAW-111publ4/html/PLAW-111publ4.htm)

An FCC notice on February 10, after Congress passed the bill but before signature, listed 190 stations that had ended or planned to end analog before February 17 and 491 with filings for a February 17 exit. This mixes completed actions with intentions and is not a final cutoff count. [FCC, DA 09-221](https://docs.fcc.gov/public/attachments/DA-09-221A1.pdf)

FCC orders required stations to file a binding termination date by March 17 and update Form 387 by April 16. Early exits generally could not occur before April 16 and required 30 days of viewer notice. Major network stations faced conditions to preserve analog coverage or provide nightlight service and market help. Guidance told viewers the nationwide switch would finish June 12 while local stations might switch sooner. [FCC, FCC 09-11](https://docs.fcc.gov/public/attachments/FCC-09-11A1.pdf) · [FCC, FCC 09-19](https://docs.fcc.gov/public/attachments/FCC-09-19A1.pdf)

The March 17 FCC notice records 927 filings to continue regular analog programming through June 12 and 158 proposals for earlier exits, subject to FCC review. The filings show staggered schedules and a plausible continuity route for antenna-only households within those station footprints. They do not verify on-air service or household reception. [FCC, DA 09-589](https://docs.fcc.gov/public/attachments/DA-09-589A1.pdf)

GAO reports NTIA's estimate of more than 4.2 million coupon requests waiting and over $210 million in converter costs without subsidy. It also reports NTIA's citation of Nielsen's estimate that more than 5 million households were unprepared on February 18, with $250 million in estimated box costs. These are administrative and modeled exposure figures, not observed service loss or realized spending. [GAO, GAO-09-502R](https://www.gao.gov/products/gao-09-502r)

Broadcasters told Congress that keeping two transmitters, extending tower leases, extra electricity, and short-term repairs could cost money. KOBI/KOTI cited a failing driver tube and possible capital work. Those January letters are stakeholder claims made before passage, not invoices or verified post-extension expenditure. [Congressional Record, local station letters](https://www.govinfo.gov/content/pkg/CRECB-2009-pt2/pdf/CRECB-2009-pt2.pdf#page=166)

## Competing approaches

A calendar-only rule keeps one national message but carries analog even where digital reception is verified and viewers are ready. A readiness-based local rule can protect underprepared viewers with continuing analog, verified digital reception, coupons, and staffed help while avoiding unnecessary duplicate-signal days. Prefer the second, with missing audience evidence left unresolved. Lost service may instead follow the digital coverage cliff or antenna limits rather than date confusion. Distinguish them using station contours and coupon wait times alongside notice and station-date changes.

## PolicyOS path and bounded replay

`policy_trajectory.py::execute_policy_trajectory` persists a candidate calendar from `TrajectoryHistory`, cohorts, capacity, and commitments. `read_policy_trajectory` replays it. `rollout_evaluation.py::execute_rollout_evaluation` consumes the replay, and `_study` computes cohort exposure by date and study limits. `run_design_workspace.py::_project_alternative` surfaces route status, delivered people, cost, limitations, and study status. It is a local candidate comparison, not an FCC decision.

The inspected artifacts lack station-by-date signal contours, receiver and provider classes, coupon delivery state, and analog transmitter or lease ledgers. This DTV case is `artifact_missing` and `bridge_missing`. Extend existing trajectory inputs only if those source-bound records can be supplied.

Replay one DMA across the February 17 baseline, the filed staggered schedule, and a common June 12 stop. Bind FCC notices and actual off-air logs to station contours, household receiver and provider classes, coupon request and redemption dates, and station power, lease, and repair records. Compare access days by household class, help workload, and analog station-days. Keep claimed cost separate until bills or operating logs resolve it. The event-order counterfactual moves the June 12 announcement before early February station-plan commitments while keeping the final law and coupon funding fixed. Without contemporaneous alternative plans, this tests sensitivity but does not identify a causal effect.

If a station notice is current but coupon records are stale and its digital contour is incomplete, keep the legal date established and recipient readiness limited or unavailable. Do not infer that no households are affected. As a negative control, changing only the analog cutoff schedule should not create access loss for digitally ready households with verified reception or for cable and satellite households. Falsify the recommendation if complete records show early exits do not change access for underprepared viewers and remaining analog days impose no material delivery or coordination cost. This replay was not run.

Pattern pass: P02 for the evidence-to-consumer bridge, P04/P05 for readiness and authority, P07/P08 for rule replay and distinct legal, notice, signal, and receipt times, P10/P14 for semantic adequacy and estimate provenance, P13 for proportional scope, and `semantic_test_missing` until a distinguishing replay is run. The output remains a limited candidate comparison. The FCC owns transition rules, NTIA coupon administration, and stations broadcast operations.
