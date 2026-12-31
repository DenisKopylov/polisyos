# Hygienic expansion keeps reused role names instance-scoped

**Decision.** When a policy-rule extension is instantiated inside a larger composition, resolve each role and evidence slot from an explicit instance binding. Allow a binding to cross into another instance only through a typed, scope-bound link. Racket offers a useful model for accidental name capture. Its lexical scopes do not establish real-world identity or authority.

## Racket source and example

The Racket Guide defines `swap` as follows:

```racket
(define-syntax-rule (swap x y)
  (let ([tmp x]) (set! x y) (set! y tmp)))
```

Its example calls `swap` inside a scope with `tmp = 5` and `other = 6`. The expected result is `(6 5)`. A text-only substitution makes the macro temporary capture the caller’s `tmp`, yielding `(5 6)`. Racket’s expansion instead keeps the template temporary separate, shown in the guide as `tmp_1`. The printed suffix is explanatory. Binding comes from syntax scopes. ([Racket Guide, “Lexical Scope”](https://docs.racket-lang.org/guide/pattern-macros.html))

Racket Reference 9.3 describes each macro call receiving a fresh macro-introduction scope. It shows a generated inner `x` failing to capture an `x` supplied by the caller. Its binding comparison examples also show that a locally shadowed `car` is a different binding from the imported `car`, while renamed import `kar` reaches the same binding. Text equality is therefore a poor binding test. ([Racket Reference 9.3, “Syntax Model”](https://docs.racket-lang.org/reference/syntax-model.html?version=9.3), [“Syntax Object Bindings”](https://docs.racket-lang.org/reference/stxcmp.html?version=9.3))

Racket also supports deliberate rebinding. `datum->syntax` gives a generated datum the lexical context of a supplied syntax object. The R6RS syntax-case example uses `(datum->syntax #'k 'break)` so a `loop` body’s `break` refers to the continuation introduced by that loop. Its example evaluates to `(a a a)`. Without that explicit construction, the body’s `break` does not refer to the introduced continuation. Racket documents `syntax-local-introduce` as flipping the current macro-introduction and use-site scopes, a wider operation that deserves a narrow purpose and adversarial case. ([Racket Reference 9.3, `datum->syntax`](https://docs.racket-lang.org/reference/stxops.html?version=9.3), [R6RS syntax-case library, §12.6](https://docs.racket-lang.org/r6rs/r6rs-lib-std/r6rs-lib-Z-H-13.html), [Racket Reference 9.3, syntax transformers](https://docs.racket-lang.org/reference/stxtrans.html?version=9.3))

## Confirmed PolicyOS path

`DelegatedActionEnvelope` in `policy-engine/src/polisyos/runtime/quality/design_axes/mandate_bounded_delegation.py` has the fixed role label `mandate_owner` alongside `mandate_owner_ref`, `required_tenant_id`, subject, runtime roles, action kind, operation ID/version, resource digest, validity, and rule version. The label is a role requirement. The owner reference and tenant scope carry instance identity.

`AgentActionAuthorityGateway.resolve_delegation_contract` in `policy-engine/src/polisyos/runtime/quality/agent_action_authority.py` reopens the signed contract and requires its verified signer identity to equal `mandate_owner_ref`. `_resolve_current_mandate_authority` selects current-owner evidence through a map keyed by that owner reference. The evidence carries its own signer identity, purpose, effective interval, revocation, delegation-rule version, and `independently_reconciled` provenance. `_read_signed_artifact` checks the artifact’s tenant and cell against the current write context, then validates kind, schema version, signature, and durable event. A role label alone cannot resolve this chain.

The consumer is executable. `resolve_effect_binding` looks up the exact `(action_kind, operation_id, operation_version)` tuple. The acquisition route calls `AcquisitionActionService.execute`, which persists and reserves a decision. `ProductionAcquisitionAuthorityProvider.for_job` reopens that decision for the worker, and `execute_bound_effect` revalidates the contract, current mandate, envelope, operation, and handler before invoking the effect.

The matching unit cases were inspected, not run. `test_foreign_mandate_signature_is_refused_with_zero_effect` shows that a foreign key claiming the expected signer identity is untrusted and refuses the action. `test_wrong_role_human_click_is_persisted_and_never_fires_effect` keeps the owner actor reference but supplies `data_steward` instead of the required role and confirms zero effect. `test_current_mandate_evidence_is_rechecked_immediately_before_effect` persists an allow, advances time beyond the evidence interval while the envelope remains live, and confirms the effect is not called.

## Inference and recommendation

Lexical identity is the binding relation for identifiers during expansion. PolicyOS identity is an actor or owner reference resolved within authenticated subject, tenant and cell context, with actual signing-key verification. Proof of mandate is a separate current, purpose-bound, rule-versioned evidence artifact whose provenance the consumer rechecks. None of these layers can stand in for the others.

Earlier `plural-02.md` covers when a representative has current mandate authority. `interactions/flight-01.md` and `quarter-01.md` trace effect enforcement and replay. This case isolates accidental capture when a composed extension reuses role labels or evidence references. The inspected action path already carries explicit owner and operation bindings. No defect or missing capability was established in that path. No generic nested rule-expander path was identified in this inspection.

Prefer the existing typed identity and artifact links when extending composition. Keep the role label as classification, with an instance-local role-slot ID, owner reference, tenant, exact operation tuple, and evidence reference in the binding. An intentional cross-instance delegation needs a typed relation that the consuming authority owner can resolve and verify for purpose, scope, signer, rule version, and time. A deliberate syntax-level rebind is only a structural analogy. It cannot grant authority.

Pattern pass: P04 covers mixed and stale status composition. P05 keeps authority purpose-bound. P07 and P08 preserve rule-version and time semantics. P10 and P32 require semantic adequacy and resolved, content-bound, verifier-backed evidence. P33 and P38 distinguish the property from a name-based proxy. P37 requires currentness and provenance predicates to be constructed rather than declared.

## Distinguishing replay

Compose two action instances, tenant A and tenant B. Both call their local role `mandate_owner`. Give them different owner references, different contract signers, separate tenant-scoped CAS artifacts, and current mandate evidence from their own designated evidence signers. Bind both to the same operation name and version to stress the identity boundary. Each instance should resolve only its own owner evidence and execute its own exact handler.

Then cross-wire B’s evidence reference to A’s artifact without changing either role label. B must refuse before the handler because owner and tenant bindings do not agree. A’s result must remain unchanged. A separate stale arm sets B’s evidence interval to end at `t + 2h`, obtains a decision at `t`, and attempts the effect at `t + 3h` while B’s action envelope remains live. The consumer must refuse the stale mandate and produce zero effect. This stale shape is already covered by the inspected unit test. The paired cross-tenant case is proposed and unrun.

Use an unrelated tenant C operation as the negative control. Changing its owner or mandate must leave A’s result and handler count unchanged. The recommendation is falsified if a supported worker path already has a paired same-label, different-owner/tenant test proving cross-wired evidence is refused, stale evidence cannot execute, and the unaffected sibling remains stable. Conversely, an allowed cross-instance binding needs explicit institutionally supplied authority evidence. Role text, lexical matching, or a declared link alone does not establish that authority.
