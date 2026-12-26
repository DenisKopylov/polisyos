# Runtime HTTP Services (`polisyos.runtime.http.services`)

`runtime.http.services` contains the application logic behind the runtime API. It owns run indexing,
timeline/debug views, artifact inspection, lineage traversal, and control-plane orchestration.

Run indexing retains a complete run-summary and run-linked artifact ownership generation;
`max_cached_runs` bounds only the full decoded-record LRU, including during refresh.
Refresh publication is serialized. HTTP lists, live snapshots and comparison candidates
filter by authenticated tenant and routed cell before pagination. Detail access requires
both values on the indexed run. Shared artifact bytes may belong to multiple indexed
tenants. `get_artifact_tenants` returns that membership set, while the legacy singular
getter returns a value only for one owner. Runtime artifact guards check the requesting
tenant's membership. CAS reads enforce tenant, cell and selected-view ownership. This index does not grant access to standalone CAS owners
without a linked run or replace configured authorization.

## Runtime 1.3 decision and draft readback

Regenerate both TypeScript clients from the same OpenAPI snapshot. Deploy the
reader before enabling new writes. Strict consumers must handle the additional
response fields and framing variants. Keep previous source profiles and
revision references available for history. On rollback, suspend draft and
position writes and retain immutable versions for a compatible reader.

- A framing edit invalidates the earlier selection. Reopen the exact revision
  as the acting subject. A refusal to source a fact leaves the need unresolved.
  A simulated compiler turn carries no external usage or billing proof.
- Read the current render's `editable_paths` before sending an edit to
  `POST /api/v1/artifacts/{packet_id}/drafts`. Only the language-specific
  operator note can be edited. Keep the selected source and parent draft
  references, the author's time and the server's creation time distinct.
  Read `/{draft_id}` and `/{draft_id}/export` on that collection with the
  exact returned identifiers and profiles. If the source has changed, retain
  the text for review and request a fresh render before exporting.
- A human position expresses support, advice, objection or recusal in one
  framing scope. Preserve order and expiry when displaying it. An unknown
  participant count cannot establish consensus. Positions and proposed
  monitoring terms confer no permission to publish, subscribe or spend.
- Candidate simulation evidence and the selected receipt remain scoped
  to the evaluated inputs. Missing measurements, stale validity or an
  unverified receipt require a limited or blocked reading. A newly persisted
  context record stores observed token quantities in schema 2. Schema 1
  records retain unknown usage. Only independent billing evidence can
  establish the amount charged.
- Check the selected packet, draft profile, template, change digest and
  exported bytes together. Preserve the draft’s unresolved rule status when
  the service cannot resolve a rule version. Keep the original source and
  the human note distinct when constructing downstream documents.
- Read the Run Paper basis at the selected packet and current claim head.
  A missing appointment or a stale head limits the projection. Even a
  complete linkage cannot confer decision or publication authority.
- Accept the new `decision_monitoring` job kind when reading the control
  queue. Treat it as a request for a future check. Its presence establishes
  neither collection nor expenditure. The worker must recheck consent and
  cost before fetching a fresh observation. A missing source adapter
  blocks dispatch. Never present an earlier packet as a new observation.
- For a reissue with changed evidence, supply the exact profiled
  `data_snapshot_ref`. Keep the source run immutable and compare the returned
  `basis_update_ref` with the submitted selection. An absent execution
  profile blocks the request. A queued run still requires a separate result
  read. Keep feedback coverage, monitoring consent and billed cost separate.

## Runtime 1.3 model selection and candidate confirmation

Send one enabled registry ID in `llm_profile_ids` for an explicitly selected
natural-language run. If supplied, the legacy model fields must agree with
that selection. A model name alone cannot disambiguate providers. A selection
records intent and never grants permission to send documents. A worker that
cannot recover the current selection and operation admission must refuse the
live request. The local simulator does not establish external availability.

Read `fallback_rules.execution_policy.multimodel_nl` from
`GET /api/v1/control/capabilities` before offering a comparison. The current N4
worker emits one proposal per job and reports `false`. A well-formed selection
of two or three profiles receives HTTP 422 with
`llm_multi_profile_comparison_not_orchestrated` before queuing. Never retry
using only the first recipient. A saved comparison shown by the artifact
inspector is candidate evidence for its exact recorded inputs.

For a configured loopback case under
`/api/v1/evidence/context-candidates/{case_id}`, upgrade the caller as follows.

1. Use `POST /proposal` for the authenticated subject, tenant and cell. Show
   the recipient, operation, source classes, tool list, spend ceilings and
   expiration before asking for consent. This operation sends no model request.
2. After approval, send exactly the returned `proposal_id`, `digest` and
   `profile_id` as JSON to `POST /confirm`. The deprecated case POST
   lacks a one-use grant and returns 403 without dispatch. Use that same selection at `POST /cancel` to withdraw it.
   Cancellation can only stop a body that has yet to be released.
3. Each case keeps one preview for three minutes in the process that issued
   it. A new preview supersedes the previous choice. Route both actions to
   that process. After a restart, expiry or a change of terms, ask for a new
   preview. Never silently resubmit a confirmed request.
4. Reopen the returned record with GET. A failed dispatch can retain a
   physical attempt and an unresolved charge. Show an unknown charge until a
   verified receipt settles that attempt. A receipt changes only the accounting
   view. Unbound historical records remain blocked and usable for diagnosis.

Source references on data needs use half-open Unicode code-point offsets into
the original field, plus digests of both field and excerpt. Reopen the exact
source before using an excerpt. Matching bytes locate the candidate and leave
its meaning and authority for separate assessment.

`context_source_claims.py` binds one explicitly supplied typed assertion to a
current Clerk context citation and its server-selected source request and span.
The holder grant must allow storage. The resulting SourceClaimCandidate records
both the source representation and context-candidate artifact as CAS inputs;
the candidate stays unverified until the separate signed-review path admits it.

## Purpose

Use this package for route-adjacent runtime API behavior that needs shared
business logic, CAS/artifact access, run lifecycle orchestration, or read-side
projections. Route handlers should stay thin and delegate behavior here.

`cycle_board_health.py` exposes the G8 metric owners and a bounded, stored G1
known-seed observation to the reviewer Cycle Board. The typed use bounds
permit reading the stored operator-global G1 report. The projection records
independent source verification, current freshness, the campaign, ceilings and
causal interpretation as unestablished. A replay pin binds the G8 registry
definition, exact stored G1 bytes, visible result and use bounds.

For an isolated internal rehearsal, set `POLISYOS_CYCLE_BOARD_LOCAL_HISTORY_SHA256`
to the exact `sha256:<digest>` of the selection under
`POLISYOS_GOVERNED_ARTIFACT_ROOT/cycle-board-local-history/<digest>.json`.
The `policyos.cycle_board.local_history.v2` selection binds the reader's tenant,
cell, authenticated issuer and effective user subject. It also binds the native
Core run ID, selected terminal manifest reference and producer commit. The
reader opens the normal terminal trace and uses its recorded window. It
resolves the exact owner inputs and outputs from the tenant's CAS and checks
that the input and outcome populations agree.

For runtime-to-CAS conformance of the built-in Plan Policy Request step, the
selected run carries the planned invocation, output key and semantic family in
its inputs. The reader reopens the exact CAS inputs and outputs. It reconstructs
the runtime output from the bound request frame and applies the original
preservation verifier to the installed lattice and candidate bytes. The
measurement is available when this result agrees with the native report.

Local G6 routing, grounded results, abstentions and unchanged blockers appear
as separate observations. An unavailable owner input gives an unestablished
signal. Campaign qualification, source verification, current freshness and
ceiling assessments retain their own evidence requirements. Keep the setting
unset for the default stored G1 view.

The observation lifecycle owner in `control/observation_lifecycle.py` uses
selected source and obligation profiles with the native budget ledger. The
owner's clock governs cadence and expiry. A pending charge keeps its reservation
until the same operation has an exact provider receipt. The paid-work ceiling
and the reserve for a still-current signature have separate accounting.

`GET /api/v1/control/jobs/{job_id}/support-status` uses the deployment-owned
`control.support_status.view` permission and the persisted job-creation tenant/cell
owner check. Its response contains only the job ID, retry attempt count, lifecycle
state, and lifecycle timestamps. The deployment permission covers that status route.

In the protected development profile, set `POLISYOS_LOCAL_ARTIFACT_GRANTS_DB` to the
absolute path of an operator-owned SQLite journal. Compose the secured app with
`enable_security_middlewares=True` and `deployment_security=build_deployment_security(config)`.
The operator initializes both journals with `LocalArtifactGrantStore.initialize()`,
provisions an exact appointment
with `issue()`, and revokes its immutable grant ID with `revoke()`. The appointment
records the issuer, audience, subject, tenant, cell, selected artifact manifest,
purpose, validity interval, assigning operator, and appointment reference. For a
managed member, use the verified issuer-qualified runtime subject in the deployment
permission and the original verified recipient identity in the appointment.

Give the exact deployment principal `artifacts.temporary_read` to reach
`GET /api/v1/artifacts/{artifact_id}/content` and `/download`. Send the exact
`manifest_profile_sha256`, `X-PolicyOS-Artifact-Grant`, and
`X-PolicyOS-Artifact-Purpose` on every request. The ordinary tenant and
artifact-admission checks still apply. Both routes serve the exact selected bytes
with `no-store` and serialize the current grant check and first selected body
handoff against local revocation. They recheck the current managed membership
revision and any selected source restrictions at the same boundary. In Dashboard,
open the exact artifact profile and supply the grant and purpose through the
temporary download form. The form verifies the downloaded content digest before
saving. Its grant values stay in the authenticated request headers.

For live review of a selected edition, the operator attaches a
`ReviewResourceBinding` to each recipient's grant and configures
`SourceRetirementService` for the same tenant, cell and content store. Use the
exact review ID, run ID when applicable, resource ID and audience. The audience
names the permitted readers of this edition. It is distinct from the identity
provider's audience. If the edition depends on governed source data, the source
owner must permit this same release audience and purpose. A narrower public
edition needs its own selected manifest and grant.

A browser with a signed-in session negotiates `policyos.review.v1` and sends
a private `review.authenticate` login frame. It must wait for the server to
select this protocol. Only the first frame may supply an access token. Keep it
out of URLs, subprotocol names and review events. The existing identity
provider checks the login before the session joins the hub. Native clients
can keep using their HTTP authorization header without the browser protocol.

Supply the opaque grant ID as `review_grant_id` alongside `resource_id` and
`audience` on `/api/v1/review/live`. The server resolves the grant for the
authenticated participant. Presence, cursors and editing leases are shared only
within this edition and audience. Messages in that room carry the exact
`review_id`, `resource_id` and `audience`. An ordinary session without a
selection stays in its own room. Opening an attachment still requires a
separate authorized artifact read. Revocation stops subsequent reads and live
delivery, including a reopened link. It cannot recall bytes already delivered.
The access trail records the actor and selected view for each admission or
refusal. An admitted send records permission at handoff and does not prove
that the browser received the message.

The operator keeps the grant journal and its sibling `.delivery` SQLite journal
together. A response exposes `X-PolicyOS-Delivery-ID` for correlating independent
readback. The delivery journal retains the exact prepared authorization and
records `not_sent` after a refusal before the body or `possibly_started` before
sending the protected body. Local transport acceptance is recorded in the access
audit. To establish receipt, pin the recipient's independent Ed25519 verification
key in the grant and use `reconcile_receipt()` with the signed delivery ID, byte
digest and observation time. `read_delivery_history()` reopens the former grant,
membership revision, and verified receipt after revocation. Existing operators
can rerun `initialize()` to provision the new journal before enabling delivery.

The LLM recipient admission remains a bounded process-local waiter queue. The internal
`control/dispatch_settlement.py` receipt records a typed pre-POST refusal or an unknown
provider outcome on the exact control-job attempt. The worker and normal failure publisher
persist it with the job's existing progress and terminal failure; an unknown outcome is not
automatically replayed. The receipt is visible through existing job progress and diagnostics.
This does not persist queued waiters or establish a per-tenant admission quota.

Ordinary NL compilation binds every factory client to the live job's logical run,
actual attempt, producer ledger and cache dependencies. `control/producer_basis.py`
reopens each actual returned pending ledger begin before dispatch and persists its typed
version2.0 receipt. The parent attaches those independent refs to the existing Core trace;
only a closed, complete admission basis can support fresh monetary reconciliation.
Closure never waits on timed-out factory callbacks, trace writers or the monetary I/O
mutex. Dependency unavailability/timeout preserves the existing typed retryable boundary
and cannot authorize replacement provider work.

Fresh job status joins the current terminal Core source, exact selected V3 proposal ref
and manifest profile, Core run and attempt, then compares the complete reopened begin set
with the current ledger. This includes actual sibling factory dispatches without a
proposal observer. Missing/extra/drifted rows or a different source withhold the cost
projection. It preserves the selected NL queue payload reader and cancelled-job
verification; historical jobs without the exact source basis are explicitly limited.

Legacy unknown tenant/actor scope remains candidate state, but ordinary queued NL work
that would create LLM producers now has an explicit costed refusal:
`nl_producer_ownership_not_established`, with authenticated scoped resubmission as the
path forward. No tenant or producer owner is synthesized from ambient context. This does
not change an unknown target-world profile into execution authority or alter pure candidate
calculations outside this protected physical-work route.

The research NL POST's existing provider preflight is a direct consumer of the shared
prepared-cache request. Its digest check and physical completion use the same real gateway
plan. Preflight retains only the cache resource/origin reference and creates fresh wrappers
per invocation; it does not share mutable tracing hooks or infer a digest from a report.
The existing pre-admission actor/run/profile/ledger and origin checks remain in force.
The actual research POST pre-admission replay, distinct same-binding reuse event, altered
or missing origin controls and late physical settlement are mandatory verification inputs.

## Candidate simulation failure outputs

`control/job_nl_execution.py` replays selected, same-job N5 artifacts before
linking them to either a compiled result or a failed Core attempt. The original
late-stage exception is re-raised; the existing Core error record and Debug view
retain its code, type, message and explicit cause. Error attributes alone grant
no output membership. Publication remains behind the canonical current-attempt
fence. Read-side numerical projection instead uses the immutable creation scope
and exact terminal attempt, so a later attempt does not erase historical N5
facts. See [the numerical owner and candidate projection boundary](../../quality/README.md#retained-candidate-n5-results).

## Role in System

- **Depends on:** `core.artifacts`, `core.contracts`, `core.trace`, `core.security`, and the domain packages used by control-plane calls.
- **Used by:** `runtime.http.routes` and the FastAPI app.
- **Boundary function:** keeps request handlers thin while centralizing runtime business logic.

## NL JSON admission

The NL request owner separates raw candidate JSON from declared closed nested DTOs before
snapshot/body serialization. Open `Any` fields retain Python-mode finite/representability
validation; only closed model subtrees use their existing typed JSON serializers. This admits
normalized typed temporal instants without laundering raw candidate datetime, byte, decimal,
unknown or non-finite values. Authorization digest and snapshot profile rules stay unchanged.
Runtime HTTP errors remain structured problems, but their exception state is mutable so ordinary
context-manager and middleware propagation cannot replace the intended status/code with a frozen
instance error.

## Selected NL advisory memory

[`control/advisory_memory_use.py`](control/advisory_memory_use.py) owns the
ordinary worker's pre-use step for the initial uncached Generic N4 draft. It
reopens the user's selected request and the server's current lesson profile,
then commits the prepared-input digest and selected references through the
same Core run's timeline. The worker checks the source again after reading
back the influence artifact. An observed withdrawal leaves the original N4
input in place. Request admission, lesson retention, and public evidence
admission keep their respective owners.

## Selected NL temporal intent

`control/temporal_scope.py` owns materialization and exact-profile replay of a caller-selected
NL request cursor. The existing intake, durable `job_created` record, admitted worker, and fenced
`job_progress` transaction carry its queue identity and typed request binding. Scope payloads
preserve unset axes and explicit nulls under Core canonical JSON 0.2; the selected manifest carries
Runtime producer, request-payload input, tenant/cell, and candidate-only job/run provenance.
`runtime_quality_artifact_refs.time_context_ref` exposes the selected cursor view through the
existing job response. This is requested-view identity only; actual data-view consumption and
policy/legal admissibility require their independent owners and remain limited until admitted.

For an explicit immutable snapshot with matching aware valid/transaction instants, the
application-owned NL context factory installs a verifier on the existing current-job context
reader. Candidate, generic-only and recursive paths use that same reader. A scoped write
returns its exact selected manifest profile; that reference is carried through the generic
handoff and family. Before the temporal callback the reader reconstructs the complete current
writer profile from the selected bytes and write contract, and refuses a missing or different
profile even when the payload bytes match. After lease/profile/content/source checks, actual
Fabric owner-query rows must reconcile to the WMR's digest/count before the context is returned.
Unsupported selection or mismatch withholds that context; omission retains the prior route.
Naive instants acquire no host timezone.

The fenced `temporal_scope_context_world_read_bindings` progress map retains each content-bound
request/job/problem/exact-context admission. Root, child and legitimate same-problem reissues
are distinct actual inputs; an existing entry cannot be overwritten. Keyed
`runtime_quality_artifact_refs["temporal_context_candidate:<key>"]` selects each exact context
view for fresh job/artifact readers. A changed same-ref replay fails the job with
`nl_temporal_scope_context_world_read_replay_changed`; the earlier immutable verified entry is a
historical admission observation, not a fresh currentness assertion. This is context admission,
not evidence that the earlier NL problem compiler consumed a later mutable dictionary update.
The WMR owner's two ordered
world-node queries are each capped at 100,000 rows; complete-world row membership remains
`not_established`. Numerical N5 consumption, immutable mutable-branch replay, full closure,
source currentness and legal authority also remain unestablished. Branch/scenario selections
and scopes lacking an explicit snapshot are explicitly limited at this bounded consumer.

## Observational source custody

`control/observational_source_access.py` reconciles an authenticated request,
current admitted job, or authorized Direct reader with the actual enforcing
Core read owner before source bytes transfer. Core retains responsibility for
current blob and exact selected-view permission checks. Source tenant metadata
remains provenance; derived candidate artifacts use the actual admitted writer
context. This scoped software check does not establish protected TC authority,
external permission issuance, source suitability, or production currentness.
See [the source-access boundary](../../../../../docs/reference/runtime-observational-source-access.md)
for supported carriers, compatibility, and verification requirements.

## Key Concepts

- **Run index** - caches run records from `core_runs_root` and handles pagination/filtering.
- **Timeline/debug** - converts trace records into ordered, inspectable runtime views.
- **Artifact inspection** - renders CAS manifest/content/schema/lineage views with redaction hooks.
- **Lineage traversal** - builds lineage graphs and completeness summaries.
- **Control-plane orchestration** - launches or reissues runs and bridges into `scientist`, `fabric`, and `lex`.
- **Search HTE completion delivery** - persists a Search-specific outbox event after a completed HTE job and retries pending rows through embedded-worker maintenance. A delivery left pending while the worker holds the job execution fence becomes eligible at the next due maintenance iteration after the handler releases that fence, while the worker remains active. The default 60-second maintenance cadence is not a delivery deadline. An injected CAS establishes filesystem delivery only through an exact `FileSystemCAS` or the `RuntimeApiContext` verifier bound to that same store; unknown backends remain pending.
- **Legacy/private selected NL final claims** - in the legacy `_execute_nl_pipeline` path, a
  selected CAS reference is resolved through its exact producer-selected Core profile before the
  inline report is admitted. When both are present, the private consumer requires their decoded
  reports to agree; a missing, corrupt, malformed, or item-level refused selected reference
  becomes a typed refusal that blocks citation/grounding admission. An inline-only report remains
  supported only when the variant has no selected reference. This private-path description does
  not establish consumption by the ordinary `/runs/nl` route. Separately, the tested normal
  POST/worker job boundary projects a shared CAS availability failure as a dependency failure; it
  is not treated as selected-artifact absence.
- **Atomic control-job admission publication** - the request owner freezes a candidate
  creation basis and prepares diagnostic payload/CAS bytes before the creation writer runs.
  The existing SQL owner records the job, actual `job_created` event/outbox, reconciles those
  facts against the prepared v2 admission bindings, and commits diagnostic rows plus their
  initial progress references together. A terminal admission refusal is initialized once;
  after publication request code only wakes the worker and cannot overwrite its progress.
  There is no reserved global event ID, staged job state or new activation owner.
- **Control-job diagnostic binding** - new creation-time diagnostics use
  `polisyos.runtime.control_job_admission_binding.v2`: exact creation-payload content, job/run,
  original artifact references, preparation time and diagnostic-only purpose. Preparation is
  not a delivered event, current-source proof, worker lease or authorization. The fresh
  `get_job_admission_diagnostic_source_event_record` reader reconciles a resolved/hash-bound
  payload with the actual unique creation event/outbox and returns its real event ID/row time.
  `RuntimeDiagnosticEventLog.load_payload` performs CAS I/O before this SQL-only reconciliation.
  Old v1 admission records and running/completed/failed bindings keep their original meaning;
  a strict v1 parser refuses the distinct v2 profile, and unknown v2 profiles refuse admission.
  Running/terminal diagnostics read their v1 source proof, prepare CAS outside the writer lock,
  then re-read the same scope/attempt/event-content binding before SQL-only append. A current
  lease loss or changed source after I/O refuses publication. Nested preparation under an
  existing Store transaction refuses before CAS.
  `prepared_at`, diagnostic `event_time` and the diagnostic/source row `created_at` retain
  separate roles: a job phase transition receives the actual recorded creation-event time,
  while its prepared CAS body is unchanged. Payload/CAS-write observations retain their own
  occurrence time; row `created_at` is recorded during actual SQL publication at
  the Store's existing whole-second UTC precision. That row time is not a total
  ordering against a source event's more precise timestamp. Readers preserve the
  actual stored value and keep the phase event's exact source time separately.
  The generic top-level `attempt` remains the control-worker lease attempt; evaluation-step
  attempts stay in their own nested rows. Dev diagnostic preparation stays best effort with
  an explicit initial limitation and only real diagnostic IDs; serious-profile failure refuses
  before job publication. A rolled-back SQL publication may leave unreferenced CAS candidates.
- **Control-job cancellation projection** - durable job `state` and response
  `execution_status` carry the cancellation disposition. The existing owner
  preserves the last worker progress and adds its verified `cancellation` record;
  a generic `progress.state` can retain the earlier pending/running observation.
  The job-status reader reconciles the cancelled row, source event and outbox
  and exposes `publication_fenced` with `physical_stop_status=not_established`.
  Generic progress does not establish current job authority or physical termination.
- **Guarded confidence risk spend** - resolves the governed N11 source through
  its real isolated owner validator, preserves source/dependency/registry and
  semantic identities, and composes the strict reviewer-only four-arm packet.
  The generic dynamic-ID projection service cannot emit this guarded source.
- **Human-decision custody** - resolves signed delegation, principal,
  reviewer-separation, presentation, and evidence-exposure inputs before using
  the existing CAS/event writer and durable one-live-record reservation. Public
  gate results remain non-authoritative projections; operational consumers
  must re-resolve the concrete deployment-attested packet.
  `HumanDecisionGateResponse` owns the wire shape. Its `x-policyos` schema
  annotation identifies the projection, audience, tenant, source and resolution
  time. Both producers must emit `operational_authority=false`. Generate the
  SDK and dashboard validators from Runtime OpenAPI. The dashboard separately
  checks reason precedence, exposure and selector consistency at read time.
- **Pre-N9 epoch-validity strangle** - after the candidate denominator is frozen, the control
  service persists an owner-derived subject, reconciles it through the same Decision Validity
  owner used by direct generation, and passes only sealed positive gate evidence to N9. Missing
  predicate-policy admission remains the exact typed negative `policy_admission_missing`.
- **Attempted-evaluation safety custody** - `control/evaluation_safety.py` composes the pure C01
  owners, persists the eight fixed artifact families through the shared CAS/event writer, replays
  public DTOs through canonical owner procedures, and emits complete-denominator informational
  metrics. `EvaluationSafetyAdmissionVerifier` is the dedicated verification-only consumer port:
  every call re-reads the certificate, decision, request, intake, and complete revision lineage from
  CAS, replays C01 with current appointed evidence, and returns C01's challenge-bound receipt
  unchanged. Initial composition and replay share one owner state machine for the complete typed
  absence lattice. Authority reuse/readback binds the exact manifest inputs and complete declared
  envelope/event context plus the deterministically derived CAS-writer attestation ref, so
  identical payload bytes cannot cross request lineage or accept a substituted attestation.
  Resolver and inaccessible-CAS failures fail closed at typed read boundaries; programmer defects
  from canonical authority owners remain visible. Challenges and consumer admission receipts
  remain non-durable and consumer-owned.
- **Attempt admission at the control lifecycle** - `control/run_lifecycle.py` recognizes only the
  strict nested `evaluation_safety_attempt` intake in workflow params or natural-language context.
  Non-simulation attempts are composed, persisted, reduced, and projected before WorkspaceLoop or
  recursive compilation; a blocked attempt terminates with the informational projection as the
  sole business output in the Core run manifest. The container constructs one verifier over its
  own store and event log, ignores promotion state, and exposes no evaluation callback. Explicit
  `simulate_only` transport remains certificate-free and is still rechecked by the evaluator owner.
- **Acquisition-growth custody** - `acquisition-growth` is one non-public,
  read-only governed projection over the complete N13a/N13b owner family. It
  separates structural routes from independently reconciled data gaps, keeps
  ranking distinct from VOI, and exposes historical non-growth and pending
  qualification without executing acquisition or publishing raw quarantine
  bodies.
- **Run-bound acquisition actions** - `AcquisitionActionService` resolves one
  verified completed natural-language run and its exact costed route, composes
  the existing PA2/DS9 gateway, reserves a durable acquisition job, and exposes
  only a strict external owner port. Recovery resumes direct re-entry from the
  persisted action head; it never repeats owner activation or treats the
  fixture badge as production authority.
- **Distinct deferred acquisition actions** - an actual terminal quarantine can
  precede a new, independently authorized job over the saved live evidence after
  policy appointment. The phase-head owner verifies the prior terminal's CAS and
  event custody before allocating the next action generation; the original terminal
  remains immutable. Pending, positive, corrupt, or unknown-effect state cannot
  authorize a fresh fetch or overlapping effect.

- **Public-decision verification reports** - `PublicDecisionVerificationService`
  serializes retained documents and signed reports with the Core encoder under
  the exact profile declared in their manifests. Finite floats therefore use
  Core's typed representation and pass strict fresh reads. Signed records
  preserve aware datetimes through Core's datetime tag so strict readers receive
  typed values; byte conformance alone does not establish DTO validity. A valid
  report authenticates its retained report bytes only; it does not confer publication
  or decision authority.

## Measurement route migration

Regenerate the runtime client and dashboard from the same OpenAPI snapshot
before consuming the new responses. Ordinary acquisition routes emit
`AcquisitionRouteProjection@1.3`. Version 1.2 stays reserved for paid input
admission. Retained 1.1 and 1.2 records have no measurement status triplet.
Leave that status unknown on older records.

Read `measurement_request_status`, `measurement_request_reason` and
`measurement_action_readiness` together. A positive value-of-information
estimate can justify review. It cannot authorize collection, payment or
release. Reopen the selected comparison, check the exact source scope,
deadline and full cost, then verify current rights with the responsible
owner. A stale comparison or unavailable measurement leaves the rest of
the acquisition route visible. Load a fresh report before acting.

## Public API

- `ArtifactInspectorService`
- `AcquisitionActionService`
- `AttractorAnalysisService`
- `DebugService`
- `IndexedRunRecord`
- `LineageService`
- `MobilityService`
- `RunIndexService`
- `ScenarioService`
- `TemporalService`
- `TimelineService`

## Internal Layout

- [`__init__.py`](__init__.py) exports the documented service classes used by
  runtime HTTP routes.
- [`run_index.py`](run_index.py), [`timeline.py`](timeline.py),
  [`debug.py`](debug.py), [`artifact_inspector.py`](artifact_inspector.py),
  and [`lineage.py`](lineage.py) own core read-side API behavior.
- [`control/__init__.py`](control/__init__.py) is the lazy package boundary for
  the existing public control API; direct child-module imports do not load the
  public API aggregator.
- [`control/api.py`](control/api.py), [`control/run_lifecycle.py`](control/run_lifecycle.py),
  [`control_worker.py`](control_worker.py), and
  [`control_plane_store.py`](control_plane_store.py) own the public service
  aggregation, run lifecycle, worker, and durable control state behind
  route-layer adapters.
- `control/run_lifecycle.py` retains the canonical service class and worker
  entrypoints. The `control/job_*.py` modules split diagnostics, scope
  admission, attempt publication, and natural-language admission, execution,
  and publication; `control/job_nl_context.py` carries typed state across those
  internal facets.
- [`control/evaluation_safety.py`](control/evaluation_safety.py) owns the typed evaluation-safety
  persistence/reconciliation adapter, the single-operation admission verifier, and the public
  metrics-projection read-identity accessor. The verifier exposes only
  `require_admission(context, challenge)` and has no route, executor, scheduler, callback,
  transport, cache, or broad control-store dependency.
- [`control/run_lifecycle.py`](control/run_lifecycle.py) owns the fail-closed composition boundary
  that invokes that adapter before an attempted evaluation can enter a runtime executor and records
  only its informational projection in control progress and terminal Core output.
- [`human_decision_contracts.py`](human_decision_contracts.py) defines strict
  route/service contracts, while [`human_decisions.py`](human_decisions.py)
  owns signed-input reconciliation, append-only record custody, reservation
  recovery, and operational revalidation. They reuse the access-audit trail and
  control-plane artifact/event path; they do not establish a second log.
  The read-authorized `POST /runs/{run_id}/human-decisions/recovery` accepts
  the original submission and exposure after a lost create acknowledgement;
  it never creates another decision or reservation. Its strict
  `pending`/`committed`/`not_established` response is historical custody only
  (`operational_authority=false`). Committed recovery joins the signed selected
  record, durable event and exact reservation generation, including expired
  history; an unresolved legacy pending submission stays not established.
  The existing record GET accepts `manifest_profile_sha256` alongside
  `record_ref` and preserves the authorized Control-to-Core run binding.
  Any subsequent action still needs fresh operational authorization; recovering
  an expired record never extends its validity or reissues approval.
- [`acquisition_surface_contracts.py`](acquisition_surface_contracts.py) owns
  the strict DS15 DTOs and sole `GapClass` enum;
  [`acquisition_surface_projection.py`](acquisition_surface_projection.py)
  recomputes the composite read projection and raw-sibling strangle. The
  governed projection service and its isolated validation worker content-bind
  all 3 N13a and 43 N13b files before serving it.
- [`acquisition_action_service.py`](acquisition_action_service.py) owns the
  run-bound costed-route projection and deferred PA2/worker composition. It
  consumes the control-plane phase-head sink and strict owner port without
  becoming a passport, overlay, epoch, or world writer.
- [`model_input_successor_action.py`](model_input_successor_action.py) binds candidate use of an
  active observation to the original blocked N5 and a separately authorized job. Its V2 history
  separates each current PA2/basis/use from the selected original numerical result. Canonical worker
  completion atomically publishes the use and optional frontier replacement; recovery reopens unique
  complete durable V5 work before restoring a missing progress pointer, without repeating N5.
- [`acquisition_n5_projection.py`](acquisition_n5_projection.py) formats the
  owner-resolved candidate N5 result, its selected manifest profile and declared
  units for the run and candidate experiment readers.
- [`acquisition_admission_bundle.py`](acquisition_admission_bundle.py) owns the deterministic,
  acquisition-only admission producer. Its default production signer slot is empty; a
  configured signer persists, signs, reconciles, reads back, and maps one bundle for the existing
  agent-action gateway, while institutional delegation and current-mandate resolution remain
  gateway-owned.
- [`acquisition_authority_configuration.py`](acquisition_authority_configuration.py)
  defines the internal, purpose-scoped deployment selectors and separate admission
  and decision signing slots. [`acquisition_authority_provider.py`](acquisition_authority_provider.py)
  composes those captured inputs with the existing PA2/DS9 owners for both HTTP
  requests and durable workers. Each use reopens exact signed delegation,
  independent currentness, action permission, and human-decision custody; an empty
  or mismatched slot refuses. Neither configuration nor an LLM appoints an owner.
  Selected decision-information failures now preserve the owner’s exact finite
  refusal code and selected plain CAS-ID replay refs through the existing decision
  writer. Whole-store read failures from this preflight or signed-source resolver
  remain dependency failures; the change does not fabricate manifest profiles or
  extend into the admission producer’s separate persistence/error path.
- [`confidence_ledger_risk_spend_contracts.py`](confidence_ledger_risk_spend_contracts.py)
  owns the four-arm transport and replay binding;
  [`confidence_ledger_risk_spend_projection.py`](confidence_ledger_risk_spend_projection.py)
  composes only worker-admitted owner facts into the C01 domain projection.
  [`governed_projection_validation_worker.py`](governed_projection_validation_worker.py)
  remains the sole `tools.*` validator import boundary.
- [`adapters/`](adapters/) contains service adapters for core runtime state and
  should stay thin.
- Scenario, temporal, mobility, attractor, feedback, and rendering services own
  domain-specific API projections without adding route logic.

## Extension Points

- Runtime middleware extensions are declared at the parent HTTP layer through
  the `polisyos.runtime_middlewares` entry-point group in
  [architecture/extension_points.toml](../../../../../architecture/extension_points.toml).
- This service package is not itself an extension host. New service behavior
  should be route-owned, covered by OpenAPI tests, and exposed through
  [`../routes/README.md`](../routes/README.md) when public.

## Tests

Run from the repository root:

```bash
uv run pytest tests/unit/runtime/http -q
uv run pytest tests/unit/runtime/http/test_runtime_api_contract_hardening.py tests/unit/runtime/http/test_api_maturity.py -q
```

Focused service tests live under
[tests/unit/runtime/http/](../../../../../tests/unit/runtime/http/). Update the
OpenAPI contract tests whenever response shape or route-visible behavior
changes.

## Operability Links

The migration owner for acquisition runtime composition is `team-runtime`.
Before enabling a route, supply its canonical owner cost-schedule row, exact
deployment-selected route/cutoff inputs and finite re-entry budget, and the
independently signed mandate, currentness, human-decision and epoch/GY admissions.
Check the route and durable job projections after each closing act. A supplier
receipt alone establishes neither GY admission nor debt-register closure.

DS9 custody runs as one guarded operation while holding the durable write fence.
A dependency timeout reports unknown acknowledgement: the original worker may
still commit a valid signed record. Preserve the fence, read the exact reservation
and signed record through their existing owners, and reconcile known committed or
recovery-required state before another action. Do not clear reservations or retry
an effect merely because its caller timed out. The same rule applies to unknown
admission/re-entry outcomes; automatic recovery only reconstructs verified known
results. Rollback must preserve these durable receipts and fences.

The dashboard's nongenerated acquisition route adapter accepts the current strict
negative/positive wire union. Native qualification and positive observation delta
remain independent of action authority and publication eligibility. The canonical
generated client is unchanged; consumers of its older strict route decoder must
adopt the current adapter/DTO before consuming these projections. See the
[acquisition movement release fragment](../../../../../release-fragments/unreleased/2026-09-13-acquisition-movement.toml)
for the compatibility and rollout boundary.

- [Runtime component SLO](../../../../../ops/components/runtime/slo.yaml)
- [Runtime component runbooks](../../../../../ops/components/runtime/runbooks.md)
- [Runtime API outage runbook](../../../../../docs/runbooks/runtime-api-outage.md)
- [Runtime graceful shutdown and stuck worker runbook](../../../../../docs/runbooks/runtime-graceful-shutdown-and-stuck-worker.md)
- [Use control plane how-to](../../../../../docs/how-to/use-control-plane.md)

## Known Shims/Deprecations

- There are no active package-local shims for `runtime.http.services` in
  `architecture/shims.toml` as of 2026-05-06. `control/__init__.py` is the real
  package initializer, not a compatibility module layered beside the package.
- The bounded lazy `control/__init__.py` package boundary is tracked in
  [architecture/module_size_budget.toml](../../../../../architecture/module_size_budget.toml)
  with owner `team-runtime` and sunset `2026-12-31`. The former `control.py`
  bytes are retained as a non-importable historical record.
- Public response changes must go through OpenAPI snapshot checks and generated
  client compatibility notes before old fields are removed.

## Current State

- Last updated: 2026-08-29
- The tree still centers on `artifact_inspector.py`, `debug.py`, `lineage.py`, `run_index.py`, and `timeline.py`.
- The control service continues to support feedback evaluation, reissue, and data/Lex orchestration surfaces.

## Run-bound predictive calibration

`predictive_calibration.py` binds the selected Core manifest to its completed control job, reopens exact candidate and observed run-root profiles, runs the existing `ForecastOwner` and empirical bridge, passes persisted evidence through the real S10 consumer, persists an exact-profile association, and appends its ref to the existing diagnostic event log. GET replay recomputes the event payload hash, reopens the association and evidence, verifies the complete run/job/control-run/manifest binding, and recomputes S10 against the selected manifest view. The projection remains limited and predictive-only with issuer, source-time, population, and counterfactual credibility marked `not_established`.

The association copies the evidence artifact's typed `failure_codes` into `evidence_reason_codes`; GET replay checks that projection against reopened evidence.

The POST producer and GET reader run inside the exact catalog source context
owned by the app's `ControlPlaneService`. Profile validation resolves its
canonical Data Forge owner from that source's configured repository and overlay
paths; absent request context fails closed for a selected profile. This path
selection establishes neither source provenance nor currentness, and the
profileless legacy request remains a candidate-only path.

The shared runtime operation owner uses the purpose-neutral `run_operation_idempotency.py` contract and a shared SQLite/PostgreSQL owner table in `ControlPlaneStore`. Its unique scope is purpose, tenant, cell, authenticated-principal digest, typed `scope_kind`/`scope_id`, and caller intent; run-bound Forecast uses the actual run id as `scope_id`, while route-owned NL pre-admission uses a fixed route scope and retains the actual candidate run id as provenance. The body digest separately binds full selected refs and the exact run-manifest profile or launch intent. Same-scope concurrent callers share one database claim across app instances, changed bodies conflict, and the Forecast publication event plus exact association ref and completed row commit in one database transaction. An interrupted process can leave `pending`; the owner does not automatically transfer or rerun ambiguous work, and requires manual reconciliation. This is local database admission, not external provider exactly-once execution. Previously published pre-R229 events do not carry the principal scope, so matching legacy retries fail with `legacy_intent_scope_unverifiable` instead of being replayed or silently duplicated. SQLite two-instance and process-race tests are authored but UNRUN; PostgreSQL runtime behavior also remains UNRUN.



R3 pre-admission is a route-owned consumer of the same SQL claim table. Its typed attempt row is a read projection; the original authenticated scope and immutable request digest bind the route identity, while append-only observation rows bind provider settlement references and admitted/refused/cancelled/failed outcomes. Initial shared claim and attempt projection commit atomically. R3 duplicate route requests cannot bypass the owner through the generic `X-Idempotency-Key` response cache; rate limiting and mutation audit still apply. Legacy Forecast rows alone receive `run` scope migration from stored `run_id`; unknown scope rows fail closed.

## Selected final-policy-claims lineage

Natural-language model variants retain the producer-selected `ArtifactRef` for their Trinity
bundle and final-policy-claims artifact alongside the legacy artifact-ID fields. The claims
artifact manifest is written with the exact selected Trinity profile as its input. The citation,
grounding, claim-registry, conflict, security, and adjudication report inputs carry the selected
claims profile through `InputRef`, so equal payload bytes from different variant lineages do not
collapse to an ambiguous artifact ID.

The current run binds each variant to the exact `ArtifactRef` returned by that variant's
producer, keyed by its immutable `model_variant_id`. It validates every legacy or typed projection
that is present against that map before downstream consumer manifests are written. A valid typed
projection can carry the edge when the legacy ID projection is absent; a matching legacy ID can
carry it when the typed projection is absent. If both projections are absent while the producer
map contains an artifact, or any supplied projection is malformed or disagrees, the selected edge
is refused. When the producer map has no entry and neither projection is supplied, the dependency
is genuinely absent; a stray typed projection is refused and legacy-only history still requires
Core to resolve one exact profile. An inline report is compared with the selected persisted report
before it is consumed. These refs identify selected stored views; they do not establish citation
quality or policy authority.

Each serious-run prompt/tool ledger is emitted for one model variant. Its CAS manifest records
same-variant producer-selected Trinity and final-policy-claims refs as `InputRef` edges derived from
the producer map, retaining each selected manifest profile even when sibling variants share an
artifact ID. The existing ledger payload keeps its strict v1 ID-string fields for rendered inputs,
outputs, and authority handoffs. The scorecard validates that payload and its runtime ledger ref; it
does not resolve those nested strings against the ledger manifest. Do not treat those legacy strings
or the ledger's reported handoff status as independent profile-qualified authority evidence.

## Bounded method-sidecar inspection

Fresh content and schema previews obtain the first selected manifest through
Core's bounded owner port at the existing `INSPECTOR_MANIFEST_MAX_BYTES` limit,
before a JSON parser or payload loader. An over-cap header or backend lacking
that bounded port refuses; there is no unbounded load fallback. Qualified `.2`
content keeps its existing interpretation.

Only `.3` MethodArtifactOutputPayload sidecars route through the public Foundry
source-owned reader. The kind is a dispatch hint; full actual selected owner,
media/schema/profile, producer revision, source roles and primitive value domain
are rechecked before the payload is interpreted. The actual Method kind or
source schema identifies that cohort even when kind and media are jointly
substituted; malformed full selectors refuse before payload load. Unknown JSON
`.3` owners refuse semantic inspection. Truly unrelated non-JSON cohorts retain
raw byte/text inspection with `canon_read_status="not_evaluated"`; that is an
unqualified projection, not canonical value or producer admission. This is a content/schema read projection, not producer authenticity,
method-result adequacy, G acceptance or a change to authority surfaces.

The fresh schema consumer oracle compares its top-level keys with the producer DTO's
actual fields and requires declared byte conformance. A schema-only dispatch removal
is a separate behavioral control; its intact/red/restored runtime checks remain UNRUN.

## Technical inspection evidence

Content and schema previews accept an explicit exact evidence artifact ID and
manifest profile through the HTTP query. The evidence is independently resolved
and rechecked against the selected source and current guarded owner scope at each
consumer gate. This authorizes only technical inspection; it does not confer
closeout, publication, claim, or raw-download authority. Requests without the
selector retain the existing authority path. Responses using the selector require
cache revalidation so a previously admitted scope is not treated as current.

## Local MethodJob charge recovery

A runtime embedding can supply `RuntimeContainerOverrides.local_paid_methodjob_profile`
to a runtime-owned `dev` Control service. Pin the tenant, cell and selected
`DataSnapshot` profile together with a `LocalPaidMethodJobWork` CAS profile containing
the method spec and the selected tariff. The provider supplies a dispatch port,
a read-only receipt port, and the public verification key for the same account.
Use the same profile and durable producer ledger when restarting the worker.

The normal NL worker records the original attempt and reservation before
dispatch. A successor verifies the receipt and selected result references
through readback. An unavailable or mismatched receipt marks the charge outcome
unknown, preserves the reservation and suppresses redispatch. The normal job API
exposes the charge and both attempt numbers after successful settlement.
The provider owns the account allowance and physical execution records.

## Organization membership and appointment authority

The protected local development profile can pin an `OrganizationAuthorityLedger`
to the Runtime API and Control worker. A managed issuer pair resolves one verified
OIDC subject and an exact tenant and cell. Its effective Runtime actor includes
the issuer and audience. A signed membership snapshot binds the source revision
and stable group IDs. Older revisions remain in SQLite for audit. An emergency
disable takes precedence over later snapshots.

An appointment gives or withholds named Runtime permissions within one cell.
Its source is an exact document digest and line range. The issuer must hold
configured competence for the actions, and the independent verifier must sign
the same appointment and delegation reference. Missing verification produces
an administrator review record. Conflicting live verified actions are held.
Current readers revalidate the proof keys, effective time, expiry and selected
revision. `/api/v1/auth/me` shows the subject's current action outcomes and
scope-limited source excerpts, with administrator visibility confined to its cell.

The worker rechecks the issuer-qualified creator before reading job inputs.
Managed review collaboration checks permission at connect, on each message
and immediately before sending a snapshot. Its rooms are isolated by tenant
and cell, while the response keeps the caller's review ID.

## Local onboarding and protected source lifecycle

The [organization operator procedure](../../../../../docs/how-to/operate-local-organization-onboarding.md)
walks an enrolled training administrator through ownership, the first admitted
source result, trial readback, transfer, and emergency revocation.

The source producer and the runtime readback fence share one configured rights
journal. Artifact views resolve exact dependencies before delivery. The worker
uses the same scope and dependencies at model admission and result publication.
The [local protected-source recovery procedure](../../../../../docs/runbooks/retained-artifact-recovery.md#local-protected-source)
covers revocation, disposal of authorized copies, and quarantined restore.

## Selected model job admission

A newly submitted natural-language job pins the server-resolved profile fingerprint
in its creation event. The worker compares it with the selected profile and
reopens the original authorized request before using the gateway. A profile
match alone conveys no permission, spend reservation or entitlement.

The control database is the queue. Each profile allows 32 waiting jobs and
8 running jobs. One tenant may occupy at most 8 waiting and 2 running slots
per profile. Jobs with unresolved tenant identity share a limited pool. Only
one lease may execute a run within a tenant across these profiles. These are
local scheduling defaults, separate from adaptive limits on individual calls.
A pending job expires 60 seconds after creation. Admission and lease attempts
reconcile deadlines. Idle stores do not run a separate expiry timer.

Read the job state and the `llm_profile_queue` progress entry together.
The queue event records the deadline and any refusal with a retry delay.
Cancellation releases a pending slot. An expired worker lease retains its slot
until reclaimed or closed. A lost provider response cannot authorize a retry.

Before upgrading, drain existing selected-profile jobs or cancel them through
the authenticated job route. Old events without the profile binding remain
readable and do not participate in these counters. Already running old workers
must finish before relying on the new limits. A newly started worker refuses a
selected profile lacking its creation binding. Resubmit only after checking
prior receipts and obtaining current approval. No history is rewritten.

## Selected snapshot origin

For a data snapshot backed by a source collection, the run evidence context can
expose the exact `materialization_refs.source_collection_ref` and list it among
`related_artifacts`. The reader reopens the snapshot and collection under the
run's tenant and cell and checks a single matching `data_ref` edge. A missing
or changed owner removes the binding on the next read. Treat the reference as
stored provenance only. It establishes neither a new retrieval nor a source
count, usage rights or freshness. A reused snapshot can have no retrieval trace.
