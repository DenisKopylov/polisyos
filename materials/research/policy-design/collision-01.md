# The shared feeder is the bottleneck

## Finding

Portfolio comparison already combines active-policy demands on a shared pool by period and recomputes persisted results. The open assumption is that one resource number and interval represent joint operating capacity.

Fleet expansion can depend jointly on buses, compatible chargers, feeder power, depot space, maintenance and available windows. A connection at the wrong depot or hour cannot serve demand. Purchasing buses does not create service.

## Primary operational counterexample

AC Transit's board approved a zero-emission transition plan in June 2022. In its discussion, the chief operating officer said existing charging facilities were already at capacity and that infrastructure funding could constrain the fleet composition. The board record also names facility footprint, deployment capacity and staffing as open considerations. [AC Transit board minutes on the transition plan](https://actransit.legistar.com/View.ashx?GUID=3FD6EA2C-6E21-4FFA-AC09-E4091B50AC32&ID=11059025&M=F#page=1)

A May 2023 board report supplies a more concrete site and time boundary. For the Oakland D4 depot it describes a planned 5.2 MW charger requirement. PG&E had earlier reported only 120 kW available; the later large-load study found no grid capacity in the first year, 60 percent of the requested power in year two only between 9 p.m. and 6 a.m., and no further capacity for the foreseeable future. AC Transit considered shrinking the fleet powered there, but said that would delay its transition and only address a long-term problem temporarily. [AC Transit board report 23-286](https://actransit.legistar.com/LegislationDetail.aspx?FullText=1&GUID=CEB17AB9-3F91-4CDE-AACA-AFB10E9257A7&ID=6213656&Options=&Search=)

GAO later reported that AC Transit buses had sat idle for six months while the local electric utility upgraded the grid. It also recorded other operators identifying grid capacity as a leading limit on battery-bus growth. This is an actual service-capability failure in the chain after vehicle procurement, rather than a model's hypothetical capacity score. The report does not establish that two policy packages historically overbooked one feeder, so the concurrent-overbooking fixture below is a test design, not a claim about AC Transit's history. [GAO, Transit Workforce Development](https://files.gao.gov/reports/GAO-25-106921/index.html)

FTA's fleet guidance reinforces the time boundary by defining peak vehicle need against the week, day and hours when maximum service runs. Its ratio is not a general spare-power measure. GAO also records battery-range, midday-charging and charger/bus interoperability constraints that make a nominal fleet count a poor proxy for available service. [FTA fleet guidance](https://www.transit.dot.gov/sites/fta.dot.gov/files/2022-11/Region-IV-GM-Webinar-November-2022.pdf#page=54)

## Architecture and verification

The nearest existing owner is `PortfolioResourcePool` and `PortfolioResourceDemand` in `policy-engine/src/polisyos/ir/loading/portfolio.py:284-378`. The model already carries owner, dimension, unit, period, population and a candidate source reference. `execute_joint_portfolio_comparison` persists a candidate-only result; `read_joint_portfolio_comparison` checks lineage and recomputes it in `policy-engine/src/polisyos/runtime/quality/design_search_portfolio.py:2170-2208`. The current path can aggregate declared periods, but the common pool's issuer, facility, electrical service, compatible equipment and substantiated availability remain evidence inputs. It should not turn a submitted capacity number into an institutionally granted connection.

Add a narrow shared-resource extension to this path. Bind a capacity claim to its issuer, canonical facility or feeder, dimension, service window, effective period and forecast status. Compose all selected demands over the same overlapping slices. Keep charger/bus compatibility and unavoidable operational constraints as typed producer evidence. If the authority for shared capacity is missing, retain the comparison as `consumer_asserted` or `not_established`.

A compact differentiating test can use the recorded 120 kW site fact as a time-bound fixture and two synthetic proposals with 100 kW each in the same window. Either one alone fits. The joint selection requires 200 kW and must show a 80 kW shortage. Two separate independently evidenced pools, or non-overlapping windows whose commitments can both be honoured, are the positive control. Removing the utility's capacity evidence, changing the facility ID, making one charger incompatible, or moving the forecast to the wrong year must suppress only the dependent availability claim. Reopen the persisted joint result after each mutation and require a changed status or a precise reason. A fresh source must supersede the old version for current use while the earlier basis stays readable.

This task extends P21's grounded capacity and P02/P35's shared-limit aggregation. It also exercises P05/P07/P08/P12: preserve the institutional signer, exact resource identity, source version, time window and producer-to-consumer binding. Existing arithmetic remains reusable; the research uncovered a source-bound operational-resource handshake and joint readback test to add to the plan.
