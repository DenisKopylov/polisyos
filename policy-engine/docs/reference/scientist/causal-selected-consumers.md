# Selected causal method consumers

Owner: `@scientist-owners`
Source of truth: `src/polisyos/scientist/nodes/builtins/simulate/run_causal_evaluation.py`, `src/polisyos/foundry/methods/catalog/causal/dowhy_identify_estimate.py`, `src/polisyos/foundry/methods/catalog/causal/did.py`, `src/polisyos/foundry/methods/catalog/causal/treatment_effects.py`, `tests/unit/scientist/nodes/builtins/simulate/test_causal_selected_consumers.py`, `tests/unit/scientist/nodes/builtins/simulate/test_causal_input_byte_binding.py`, `tests/unit/scientist/nodes/builtins/simulate/test_did_diagnostic_consumer.py`, and `tests/unit/scientist/nodes/builtins/simulate/test_tmle_selected_consumer.py`

`RunCausalEvaluationNode` checks evaluation admission before starting its primary
causal job. A resolved numerical source and a successful backend call do not grant
evaluation permission or establish that real-world identification assumptions
hold. Synthetic backend receipts exercise the numerical bridge separately.

Before admission, the consumer resolves every actual top-level causal input
through the exact typed Core CAS view. It recomputes the byte digest and checks
manifest identity, kind, media type, integrity and size. The optional staged
contract, bundle and intake receipt form a complete three-reference set. Missing,
extra or duplicated offered input identities cannot reach the verifier or job.
This profile projects the verified byte digest into the PDC input hash; it does
not infer a semantic hash from an arbitrary payload field. A source owner using
a distinct semantic content hash must supply its supported resolver contract.
Every subsequent causal input and output-contract read keeps the selected typed
reference, including its manifest profile. Method and refusal lineage uses the
existing Core reference-to-lineage projection. Reading by physical ID alone can
select a different manifest for the same bytes and is insufficient for this
contract.

Binding tests are `test_causal_input_byte_binding.py` beside the node tests.
They use actual persisted CAS sources for input identity and untrusted contexts
only for refusal controls. They do not demonstrate a lawful positive admission.
That replay requires the source owner's typed manifest/bytes/projection and the
Runtime owner's current intake, revision lineage, appointed verifier and context;
the consumer creates its own fresh challenge.

The primary job includes the actual observational artifact in its input lineage.
The selected DoWhy profile runs the pinned Python 3.12 worker through the existing
method runner while the application remains Python 3.14. The parent resolves the
source, validates the primitive response, reads the persisted method artifact,
and reconciles its complete consumed report and uncertainty projection. A
consistent replacement of both the peer report and stored report must still
agree with the canonical producer projection of the validated worker result.
Point-only results retain their unavailable interval and cannot acquire an
eligible confidence envelope through this bridge.

The selected Standard and Staggered DiD consumers recompute their complete
diagnostic basis and typed results using both materialized input and the actual
source artifact. Changing `time_treatment`, or coherently replacing a diagnostic
and its hash, cannot reuse a stale claim. The staggered consumer separately
recomputes the fixed participation target. It reconciles
the typed peer report and derived envelope against the persisted method result.
This establishes input and output identity; its scientific interval remains
limited to the declared independent-unit profile.

`test_did_diagnostic_consumer.py` exercises genuine jobs and independent fresh CAS
readers. A changed diagnostic window can preserve theta_sel and its entire target
contract while failing diagnostic reconciliation. This is descriptive diagnostic
custody, not causal-identification or evaluation authority.

The canonical cross-sectional TMLE method uses the existing typed HTE route.
The primary consumer preserves the full covariate/confounder materialization,
compares it with the actual selected CAS source, and reconciles the complete
report and envelope with the maintained producer's projection of its persisted
native `result`. Regular iid inference retains the numerical interval;
unsupported profiles retain the descriptive result and a point-free failure
report. Both remain non-gating until the existing authority contract is admitted.
`test_tmle_selected_consumer.py` exercises configured native jobs and fresh CAS
readers, changed adjustment inputs and substituted report quantities. This
numerical bridge does not prove a production common-pool workload or budget.

An evaluation that explicitly selects a binary event estimand can add
`scientist.node_run_binary_risk_sensitivity@1.0.0` after the existing causal
evaluation. The node consumes the selected persisted TMLE result and writes
its own diagnostic slot. It revalidates the chosen evidence on each attempt;
if the selected source is withdrawn, the next attempt withholds that slot.
The Runtime reader also checks the latest successful producer identities and
outputs against the selected sealed Core journal. The value remains a
diagnostic candidate and leaves Phase5 required sensitivity unestablished.

The defining numerical tests are
`tests/unit/scientist/nodes/builtins/simulate/test_causal_selected_consumers.py`.
They run genuine method jobs and CAS readers, compare the DoWhy interval against
independent OLS, and preserve real source/backend markers while changing consumed
quantities. The same file checks that a node lacking evaluation admission refuses
execution. A production-authority success requires the existing grounded inputs
and admission verifier; its local replay belongs to G.

For the target and scientific profile, see
[causal statistical validity](../foundry/causal-statistical-validity.md).
