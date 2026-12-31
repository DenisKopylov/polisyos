# Team science revocation must replay method selection

*Candidate research. No implementation or experiment was run.*

## Decision and inspected path

Keep direct-fit invalidation for source rows used only in a fitted model. Permit row subtraction only when it matches clean replay. When a source helps compare variants, sets shared normalization or vocabulary, or seeds reusable team memory, invalidate the affected selector and its descendants. Replay with the same rule over complete, authorized inputs. Partial lineage leaves the successor choice limited and unresolved.

PolicyOS already has two useful owners. `scientist/methods/search/lifecycle.py::_build_lesson_hints` calls `LessonRegistry.query_with_transfer` and turns retrieved cards into search hints. `scientist/methods/search/funnel/level1_heuristic.py::_query_lessons` also retrieves lessons while evaluating candidates. `LessonCard` stores run and candidate identity, failure-card refs, and trace refs. `tests/unit/scientist/search/test_lesson_transfer.py::test_invalidation_beats_transfer_materialization` confirms that explicit invalidation prevents a contradicted card from transferring. This is a reuse point, but it does not connect an input-use withdrawal to every winner or lesson derived from that input.

`foundry/methods/selection/receipt.py::MethodSelectionReceipt` binds the chosen method, ranked alternatives, denominator, selection-context hash, and content hash. The schema has no per-score source or preprocessing refs. In these inspected paths, the source-use event to receipt and memory bridge is `bridge_missing`; a replay/removal semantic test is `semantic_test_missing`. This is a scoped finding, not a checkout census. `horizons/precedent-06.md` already covers stale fit dependents, refit, SISA, and exact row subtraction. `interactions/voice-06.md` distinguishes recorded input from authority to claim consent. This case concerns selection changing the winner and shared memory.

## Evidence and boundary

Bourtoule et al. define SISA around a point included in a training shard. Official `sisa.py` hashes each slice, resumes from a checkpoint, and trains retained batches. The paper’s Purchase example uses 20 shards with 50 slices and reports a 4.63× speedup with under two percentage points of accuracy loss for its evaluated request load. This supports selective rebuild of direct training state. It does not replay validation-based method choice or shared transforms. [SISA paper, §§I and IV](https://doi.org/10.1109/SP40001.2021.00019) · [official SISA code](https://github.com/cleverhans-lab/machine-unlearning/blob/master/sisa.py#L1083-L1244)

Suriyakumar and Wilson show the selection dependency directly. Their NeurIPS 2022 Proposition 1 proves that approximate removal on an ERM model can fail the deletion reference after cross-validation selected its hyperparameter. The result is scoped to their ERM and unlearning assumptions, but it rules out assuming that absence from fit rows means no downstream influence. [NeurIPS 2022 paper, §5, p. 8](https://papers.neurips.cc/paper_files/paper/2022/file/77c7faab15002432ba1151e8d5cc389a-Paper-Conference.pdf#page=8)

Sepahvand et al. model a data owner forbidding direct training while allowing indirect validation. Their method selects static auxiliary examples for training and uses a relaxed non-privacy definition in a specific transfer-learning setting. This supports recording purpose and effective time on each use. Replay is needed when the withdrawn purpose covered selection itself. [Data Selection for Transfer Unlearning, §§1 and 4](https://arxiv.org/abs/2405.10425)

Correction replaces an inaccurate value and replays it when source use remains authorized. Permission withdrawal closes a specified future use even if the content remains accurate. In the EU personal-data setting, GDPR Article 16 covers rectification, Article 7(3) says consent withdrawal does not undo earlier lawful processing, and Article 17 sets erasure grounds and exceptions. These provisions do not govern every source license or contract. [GDPR, Articles 7 and 16–19](https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng)

## Distinguishing replay

Use two methods with identical fit rows that exclude source S. Lower validation loss wins. On two validation units, A scores 0.10 and 0.30, mean 0.20; B scores 0.20 and 0.22, mean 0.21. A wins. If S is the first unit and its selection use is withdrawn, replay over the remaining authorized unit gives A 0.30 and B 0.22, so B wins. Direct-fit-only handling keeps A current and misses the changed choice. If S built a shared vocabulary or normalizer, rebuild it before rescoring both methods.

In a partial-lineage arm, S’s ref for A resolves but B’s score ref or transform profile is missing. Keep the old receipt historical and the successor ranking limited. Do not assert B as the winner. For an independent sibling search whose selector and transform use a disjoint source set, require the receipt, winner, and memory cards to remain unchanged. This exact synthetic check was not run.

Reuse the selection receipt and `LessonRegistry.invalidate`, adding purpose-scoped input refs and a replayable selector closure. Keep the old decision readable with its historical basis. Emit a successor receipt only from a complete retained denominator, then invalidate or regenerate derived lesson hints. The source owner or competent institution supplies correction or permission authority. PolicyOS can custody its selector replay and currentness. Without provider-produced, verifiable evidence, it cannot claim deletion from an opaque external model.

Pattern pass: P01/P02 for the missing source-to-consumer bridge, P07/P08 for rule and permission time, P10/P11 for semantic adequacy and balanced memory, P15 for candidate authority, and P25 for a replayable search frontier. Falsify the missing-capability finding if an existing verified event path already replays these inputs after restart, or if complete manifests show the source never entered any candidate score or shared transform.
