# Out-of-order arrival of official chart revisions

## Decision

Should a PolicyOS consumer make the last arriving chart/export revision current, or maintain a verified projection per issuer, item lineage, and claim scope while retaining exact historical handles? Recommend no generic receiver until an actual PolicyOS-owned import and consumer are admitted. If admitted, extend the currentness/custody owner with a per-lineage projection. Arrival time or revision number alone cannot establish authority across issuers, lineages, scopes, unresolved successors, or withdrawals.

## Confirmed path and boundary

`GET /api/v1/public-decisions/verification?record_id=...` addresses an exact public record. Metadata verifies that record, and its document representation returns bytes for the same locator. `GovernedPublicRecordOwner.verify` authenticates record and signature/key trust, then reports read-time custody and currentness. It does not select a newest incoming record. `build_public_export_bundle` creates a snapshot that can include public revision states. It is not a receiver.

`SignatureCurrentnessMemberRead` has internal revision/successor refs. `make_public_signature_observation_reader` projects a receipt to binding, observation time, coverage, and disposition. It does not compare 2, 1, and 3. `interactions/frontiers-03.md` marks public transition heads `surface_out_of_scope` pending admitted profile scope. I found no demonstrated public-consumer defect. A general receiver has no admitted owner or prerequisite chain, so it is `absent/unallocated`.

This differs from `followup.md`’s late correction probe, which stales work against an exact corrected basis and checks duplicate delivery. Earlier revision notes cover evidence freshness, coherent cuts, and edition/correction lineage. They do not establish public projection precedence under out-of-order arrival.

## Evidence and interpretation

IPTC NewsML-G2 2.28 increments an item version when content is updated. With GUID and version, a consumer checks that exact version. For a GUID-only request, the provider returns its highest numbered version and a consumer treats a delivered version as latest. IPTC defines `usable`, `withheld`, and `canceled`. Withheld may later be released or canceled. Canceled is final. Recipients must not use withheld or canceled items. These are identity, retrieval, and publication-status rules. IPTC does not specify a general asynchronous receiver algorithm for deliveries 2, 1, 3. Provider resolution of a GUID-only request does not establish a PolicyOS rule to choose the global maximum across issuers or scopes. [IPTC NewsML-G2 2.28, §§2.3, 2.7.2, 2.8.1](https://www.iptc.org/std/NewsML-G2/2.28/specification/NewsML-G2-2.28-specification.html)

BLS CES vintage tables keep publication-date values, first/third preliminary values, and revision deltas. Survey returns and benchmarks update this statistical lineage. That does not authorize a value for every PolicyOS claim. [BLS CES Vintage Data](https://www.bls.gov/web/empsit/cesvininfo.htm), [BLS CES FAQ](https://www.bls.gov/web/empsit/cesfaq.htm) ONS distinguishes revisions using improved methods or later data from corrections addressing mistakes. Change purpose matters alongside sequence. [ONS Revisions and Correction of Errors Policy](https://www.ons.gov.uk/methodology/methodologytopicsandstatisticalconcepts/revisions/guidetostatisticalrevisions)

Kafka Streams 3.9.2 is a bounded materialized-view analogue. `RocksDBVersionedStore.put` keeps timestamped versions and rejects records older than its grace period. Its `shouldRestore` test restores non-sorted timestamps and checks latest and as-of reads. This tests replay under timestamp ordering. Kafka’s stream-time/grace model does not resolve issuer, legal scope, correction authority, or PolicyOS publication status. [Kafka 3.9.2 RocksDBVersionedStore.put](https://github.com/apache/kafka/blob/3.9.2/streams/src/main/java/org/apache/kafka/streams/state/internals/RocksDBVersionedStore.java#L122-L145), [Kafka 3.9.2 shouldRestore test](https://github.com/apache/kafka/blob/3.9.2/streams/src/test/java/org/apache/kafka/streams/state/internals/RocksDBVersionedStoreTest.java#L584-L602)

## Candidate receiver behavior

Input binds issuer, stable GUID, version, content digest, claim scope, source status, source-created and effective times, PolicyOS receipt time, and authority evidence for that issuer and scope. Output separates a scoped active projection from exact historical handles, with unavailable, withheld, canceled, or contested status. Historical handles remain readable only within the reader’s permitted scope. They grant no right to republish withdrawn content. Signature currentness and source publication status stay distinct.

For one verified issuer, GUID, and scope, deliver usable version 2, then 1, then 3. Version 2 becomes active. Version 1 remains a historical handle where authorized and does not displace 2. Version 3 advances the projection only after issuer, lineage, scope, status, and content binding pass. If version 2 is withheld, late version 1 cannot reopen publication. A later usable version 3 can restore the projection under source status rules. Different digests claiming version 3 for the same identity leave the conflict unresolved for review.

Cancellation is a negative control. If version 2 cancels this item, late usable version 1 and a purported usable version 3 for the same item leave it closed. Treat contradictory v3 as unresolved evidence. A version 9 from another issuer, GUID, or scope leaves this projection and an unaffected sibling unchanged. Legal effective time, source version time, receipt, observation, and export time remain distinct under P08.

Last-write-wins follows receipt order and can reactivate version 1. Global maximum-number selection can let an unrelated or unverified version 9 win. Scoped version comparison helps only after the owner verifies the same lineage and source-issued semantics. PolicyOS remains responsible for its own published signature and consumes outside revisions as typed evidence.

Pattern pass: P05/P32 constrain authority, P04/P09 status and withdrawal, P07/P08 replay and time, and P01/P02/P10/P12 the bridge and semantic control. The hypothetical receiver lacks an admitted producer, owner, consumer, and semantic test. The current `surface_out_of_scope` decision is not an implementation failure.

## Distinguishing test and limits

If a consumer is admitted, replay 2, 1, 3 twice, including after restart. Compare active projection and historical handles after each event. Then deliver conflicting version 3 bytes, the cancellation sequence above, and wrong-issuer/GUID/scope version 9. The conflict must hold the projection for review. Each negative control leaves the target and sibling unchanged. Falsify this recommendation if the verified source contract defines a different successor relation and the owner resolves it for this scope. This candidate experiment was not run. No external client delivery or service was exercised.
