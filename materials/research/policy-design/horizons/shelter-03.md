# Acolhida scopes address alternatives and undocumented family ties

**Decision.** Reuse the existing Claim owner for an Acolhida evidence review, with a versioned, operator supplied map from each proof purpose to its admissible input. Do not accumulate one cross route checklist. The record separates migration status, receiver residence, relationship, border registration and arrival. The 2021 document details may have changed.

## What the Brazilian sources establish

I read Law 13.684 of 21 June 2018, Federal Committee Resolutions 10 (1 November 2019) and CFAE/SE/CC 2 (26 July 2022), the second edition of the 2021 *Guia de Deslocamento*, and MDS’s current Operação Acolhida page. The law organizes emergency assistance and requires prior consent for relocation. Resolution 10 makes Sistema Acolhedor the official interiorization database. Resolution 2 assigns the federal subcommittee authority to establish interiorization rules and coordinate voluntary selection. MDS currently names itself subcommittee coordinator. See the [law](https://www.planalto.gov.br/ccivil_03/_ato2015-2018/2018/lei/l13684.htm), [2019 resolution](https://www.gov.br/mme/pt-br/arquivos/do-04-11-2019-s1.pdf#page=8), [2022 resolution](https://pesquisa.in.gov.br/imprensa/servlet/INPDFViewer?captchafield=firstAccess&data=27%2F07%2F2022&jornal=515&pagina=2), and [current MDS description](https://www.gov.br/mds/pt-br/acoes-e-programas/operacao-acolhida/operacao-acolhida).

The [2021 guide, second edition](https://blog.mds.gov.br/redesuas/wp-content/uploads/2021/09/GUIA-DE-INTERIORIZACAO-ed2.pdf) says it compiles approved rules and flows. Its family and social reunion sections separate these questions:

| Claim | Scope-bound record in the guide |
| --- | --- |
| Beneficiary identity and migration regularity | Both routes list proof of regularization such as a refuge protocol, temporary residence protocol, provisional or national migration registration document, plus a valid photo document. CPF, travel fitness and voluntariness are separate items. |
| Receiver’s destination address | A lease or residence bill in the receiver’s or property owner’s name is listed. If there is no lease, the guide lists a property owner’s declaration together with a residence bill. This alternative supports the receiver’s address. |
| Relationship and route | Family reunification concerns family members regularly resident elsewhere who are willing and able to provide support and housing. Social reunion includes friendship or affection and a family tie that cannot be documented. Its receiver must be over 21 and show compatible income. The guide’s family section does not enumerate a complete list of family tie documents. |
| Border entry and arrival | Resolution 2 assigns border registration and regularization to the reception, identification and triage subcommittee. The guide describes a journey from triage to the destination. Neither source makes a host’s bill a substitute for border registration or proof that a trip was completed. |

Here “alternative proof” has two scopes. Address documents serve the same destination purpose. An undocumented family tie follows a different route. Neither changes the status and photo document requirement. The public records do not enumerate family tie documents for family reunion or establish whether the 2021 checklist remains current.

## Existing producer and consumer

In `policy-engine/src/polisyos/scientist/evidence/claims/source_semantics.py`, `persist_source_claim_candidate` reads a document span, checks source class against the typed assertion and persists it under a source use request. `read_source_claim` reopens the source, checks current rights and time window, verifies a signed independent review and reviewer appointment, then emits a bounded `ClaimRecord`. The appointment binds source holder issuer, evidence role, purpose and audience. `persist_source_claim_projection` sends it through the native Claim Ledger owner. The existing `test_native_source_claims_and_current_withdrawal` rejects a wrong-subject review despite a matching quote and leaves missing review not evaluable. I read but did not run the test.

This is a real source to consumer path with generic factual, causal, legal, participation, expertise, preference and feasibility roles. It has no Acolhida route or purpose binding a host address bill to destination or a document to status, kinship or arrival. A targeted search of `policy-engine/src` and `policy-engine/tests` found no Acolhida producer. The route to evidence bridge is `bridge_missing` in this path.

## Rival and deciding replay

An accumulated checklist risks treating one source as general proof. A scope bound table records each claim, issuer, route, rule edition, date and accepted form separately. Reuse the current owner and let the federal operator decide route eligibility. PolicyOS can preserve what each document establishes and where it cannot be used.

Use an aggregate synthetic case. A receiver has no lease. A property owner’s declaration and utility bill identify the same destination. The beneficiary has a listed migration regularity record and valid photo document, while family tie documents are unavailable. If current operator rules agree and receiver conditions hold, the case may enter social reunion review. The address pair says nothing about identity, relationship, entry or completed arrival. A bill for another municipality or a declaration from someone who is not the property owner leaves destination unresolved. As a negative control, put the same bill in the receiver’s name. The guide lists both name variants, so destination should stay equivalent while identity, relationship and arrival stay unchanged.

This proposed semantic test was not run. Compare checklist and purpose scoped readers on the events above, a wrong issuer or purpose, missing review and unchanged identity and border records. Falsify the recommendation if a later subcommittee rule changes these alternatives or the replay cannot preserve route and independent claims. P04/P05/P07/P08/P10/P12/P32/P37/P38 apply. Route and accepted purpose are institutionally supplied and versioned. The reader can resolve and expose evidence but cannot authorize interiorization.
