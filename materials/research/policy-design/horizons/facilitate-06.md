# Keep a private candidate separate from the issued public record

*Candidate research.*

Should accepting a changed candidate automatically change the audience-visible record? Keep the explicit issue request. Extend the existing handoff enough to bind reviewer confirmation to the exact candidate. Candidate means private review. Issue readback confirms owner admission, not delivery.

## Confirmed PolicyOS path

`GovernedPublicRecordOwner.prepare()` resolves a packet-bound claim snapshot, projects its public document, persists a private draft, and returns ref and digest without writing an issued index. `issue()` re-prepares, checks mandate and signer scope, re-resolves the source before signing, persists issuance and public-read closure, then returns a record ID. `verify()` authenticates the historical admission while leaving current policy authority `not_established`.

`issue_public_decision_record()` in `policy-engine/src/polisyos/runtime/http/routes/public_decisions.py` exposes `governed_public_record_candidate` and `governed_public_record` on an authorized POST. Candidate returns `candidate_ref`, `public_document`, and `public_document_digest`. The route binds request intent to principal, tenant, class, packet, candidate, and digest. Issue calls `owner.issue()`, verifies the returned ID, then returns `public_path`. The caller selects an owned run and cannot submit a document.

`PublicDecisionViewerPage` and `publicDecisionVerification.ts` read issued IDs with `no-store`, omit credentials, and compare download bytes with the displayed digest. They have no candidate view. `test_empty_slot_prepares_private_candidate_without_public_index` checks owner privacy. `test_real_owner_signed_mandate_issuance_readback_and_custody` checks governed issue/readback. `test_owned_run_packet_is_redacted_issued_and_publicly_verified` covers the report-only HTTP default. No candidate-handoff route test is present. Tests were inspected, not run.

An exact record GET verifies historical issue. Alias resolution selects under the current disclosure mandate. Neither acknowledges delivery. This path has one shared `PUBLIC` projection and no recipient-specific view.

## OBS precedent and limit

OBS Studio Mode shows the edit scene as Preview and current live scene as Program. A deliberate Transition swaps the edit into live output. OBS says viewers cannot see Studio Mode. Its frontend API separately sets the preview scene and triggers preview-to-program transition. [OBS Studio Overview Guide](https://obsproject.com/kb/obs-studio-overview) · [OBS Studio Frontend API](https://docs.obsproject.com/reference-frontend-api)

OBS can project preview, program, and other scene compositions to separate displays. This distinguishes output scope, though a projector choice is not a policy audience contract. [Power of Projectors](https://obsproject.com/kb/power-of-projectors)

OBS issue #14217 reports a 33.0.1 UI sequence that double-clicks a third scene during a fade. The reporter says the transition is refused while Program still shows the second scene, but the frontend getter reports the third. Disabling Studio Mode then cuts to the refused scene. At the pinned source, `TransitionToScene` assigns `programScene` before checking whether another transition is active. I read the report and source but did not reproduce it. This reported defect is not evidence about PolicyOS. It shows why request, stored selector, and output need separate readback. [Issue #14217](https://github.com/obsproject/obs-studio/issues/14217) · [Pinned transition source, lines 304–344](https://github.com/obsproject/obs-studio/blob/7e3aa99811798255bd1a13a6da7260ada76a4d95/frontend/widgets/OBSBasic_Transitions.cpp#L304-L344)

Prior work already separates receipt from result in `synthesis.md` and `followup.md`. `interactions/visual-07.md` binds edit canvas to export. `elegance-04.md` covers changed comparison frames. `publicdesk-00.md`, `publicdesk-02.md`, and `publicdesk-07.md` cover public payload and receipt. `edition-02.md` and `edition-06.md` cover candidate preview and dependent review. This case isolates candidate-to-public issue.

## Options and recommendation

One option issues the public record when a reviewer accepts a candidate. It reduces clicks but combines private review with a durable public effect. A stale source or refused issue can leave the reviewer believing new output is live.

The other keeps a separate issue request. Extend `prepare()` with a reviewer comparison bound to reviewer, candidate ref, digest, exact source ref, rule version, and review time. `issue()` remains the only path to a public record and rechecks its inputs. Require new review if source or mandate changed. This reuses the canonical owner and preserves the explicit transition. The reviewer receipt records scoped review, not institutional adoption or current policy authority.

Show `Private candidate` with digest and source basis beside `Issued public record` with record ID and verification status. Offer inspect, compare, return to source owner, and issue as distinct actions. Stale candidates keep history and cannot issue. Refusal keeps the old record visible. Replace that panel only after exact owner readback. Issuance is not delivery. Per-recipient views require an institutional distribution contract.

## Distinguishing replay and pattern pass

Use two synthetic, independently eligible source and mandate pairs. Issue A under alias A, then prepare candidate B for review. Prepare fresh candidate C under a second valid pair. Attempt to issue C using only B’s review. It must refuse because reviewed ref and digest differ. After explicit review of C, issue it and require the public viewer to verify the returned record and bytes against C’s reviewed digest. The reviewer surface and public viewer are the two consumers. A no-issue control leaves A’s exact response unchanged and creates no C record. Source staleness alone is insufficient because existing gates can already refuse it. If A later becomes stale, `test_public_alias_withdraws_stale_head_but_keeps_signature_as_history` shows exact A remains historically verifiable while its alias can withdraw. The replay is proposed, not run.

Keyboard navigation must reach each action with visible focus. Announce status without moving focus under WCAG 2.2 SC 4.1.3. Use no transition animation. [WCAG 2.2 Status Messages](https://www.w3.org/TR/WCAG22/#status-messages)

P01/P02 identify candidate-to-issue `bridge_missing`. The dashboard reviewer surface is `surface_missing` for that path. Review-bound issue is `semantic_test_missing`. P03/P04/P05/P08 cover audience projection, composed status, authority, and time. P10/P29/P32 require content-bound readback. P13 favors the existing owner.

The recommendation is falsified if a current caller records a reviewer decision bound to candidate ref and digest, then verifies it against current source and mandate at issue. OBS supplies a transition model only. PolicyOS issuance is a signed public record, not a livestream switch. Actual recipient reach remains unestablished.
