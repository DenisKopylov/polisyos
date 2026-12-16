# Scientist Publishing

`polisyos.scientist.publishing` is the canonical hub for decision-grade export
and publication helpers. The decision-grade compiler implementation lives in
`polisyos.scientist.publishing.publisher`. Runtime reads the same
`DecisionGradeExport` type through the lazy package facade. Decoding a stored
preview confers no permission to publish.

The legacy `publish_decision(state)` helper only assembles a candidate packet.
It copies simulation results and feedback supplied by the caller. It neither
checks the current Claim head nor signs, persists or releases a decision.
Treat its governance field as unverified input.

Decision-grade publication accepts a content-bound Claim owner key and resolves
the current Claim Ledger head through the container-owned port. Production
callers cannot inject ledger bytes, a ledger ref, an artifact store, a shaped
head, or pending markers. Public output fails closed for stale, absent,
unverified, or bridge-pending heads; reviewer and machine projections preserve
the complete lifecycle history and its limitations.

The former `polisyos.scientist.publisher` module has been retired.
