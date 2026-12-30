import { z } from "zod";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { coreArtifactRefSchema } from "@/shared/lib/domain/evidence";

const id = z.string().trim().min(1);
const bindingStatus = z.enum(["reconciled", "not_established"]);
const compositionStatus = z.enum(["complete", "partial", "contested"]);
const variantCompletionStatus = z.enum(["complete", "partial"]);
const supportStatus = z.enum([
  "references_present",
  "not_established",
  "unsupported_claims_present",
  "selected_claims_supported",
]);
// The Python producer also treats the four information separators as whitespace.
function isProducerWhitespace(character: string): boolean {
  const code = character.charCodeAt(0);
  return (code >= 28 && code <= 31) || /\p{White_Space}/u.test(character);
}

function trimProducerWhitespace(value: string): string {
  let start = 0;
  let end = value.length;
  while (start < end && isProducerWhitespace(value.charAt(start))) start++;
  while (end > start && isProducerWhitespace(value.charAt(end - 1))) end--;
  return value.slice(start, end);
}

// Fold one scalar at a time so final sigma does not depend on its neighbours.
function foldProducerCharacter(character: string): string {
  if (character === "\u0131") return character;
  if (character === "\u1e9e") return "ss";
  if (/\p{Script=Cherokee}/u.test(character)) return character.toUpperCase();
  return character.toUpperCase().toLowerCase();
}

function producerSignature(value: string): string {
  let signature = "";
  let pendingSpace = false;
  for (const character of value) {
    if (isProducerWhitespace(character)) {
      pendingSpace = signature.length > 0;
    } else {
      if (pendingSpace) signature += " ";
      signature += foldProducerCharacter(character);
      pendingSpace = false;
    }
  }
  return signature;
}

const comparisonSignature = z
  .string()
  .refine((value) => trimProducerWhitespace(value).length > 0);
const majorRecommendation = z.object({
  signature: comparisonSignature,
  policy_action: z.unknown().optional(),
});
const variant = z.object({
  model_variant_id: id,
  model: id,
  variant_ref: z.object({
    model_variant_id: id,
    trinity_bundle_ref: id.optional(),
  }),
  major_recommendations: z.array(majorRecommendation),
  status: id,
  verdict: id.nullable(),
  completion_status: z.enum(["complete", "incomplete"]).optional(),
  selected_for_workflow: z.boolean().optional(),
});
const row = z.object({
  profile_id: id,
  profile_fingerprint: z.string().regex(/^sha256:[a-f0-9]{64}$/),
  model_id: id,
  model_variant_id: id.nullable(),
  outcome: id,
  verdict: id.nullable(),
  bundle_ref: coreArtifactRefSchema.nullable(),
  bundle_readback: z.enum(["matched", "not_established"]),
});
const report = z
  .object({
    schema_version: z.literal("policyos.scientist.llm_model_adjudication.v1"),
    status: z.enum(["pass", "fail", "partial", "contested", "not_established"]),
    authority_effect: z.literal("none").optional(),
    composition_status: compositionStatus.optional(),
    variant_completion_status: variantCompletionStatus.optional(),
    selection_binding_status: bindingStatus.optional(),
    roster_binding_status: bindingStatus.optional(),
    support_status: supportStatus.optional(),
    selected_evaluator_outcome: z.string().nullable().optional(),
    selected_variant_id: id.optional(),
    decision: z
      .object({
        status: z
          .enum([
            "adjudicated",
            "selected_without_disagreement",
            "partial",
            "not_established",
          ])
          .optional(),
        composition_status: compositionStatus.optional(),
        variant_completion_status: variantCompletionStatus.optional(),
        selection_binding_status: bindingStatus.optional(),
        roster_binding_status: bindingStatus.optional(),
        support_status: supportStatus.optional(),
        selected_evaluator_outcome: z.string().nullable().optional(),
        selected_variant_id: id.optional(),
      })
      .optional(),
    variant_claims: z.array(variant).max(3),
    disagreements: z
      .array(z.object({ code: z.literal("multi_model_policy_disagreement") }))
      .max(1),
    profile_comparison: z.object({
      schema_version: z.literal("polisyos.scientist.llm_profile_comparison.v1"),
      authority_effect: z.literal("none"),
      selection_basis: z.literal("explicit_user_selected_profiles"),
      status: z.enum(["complete", "partial", "contested"]),
      profiles: z.array(row).min(2).max(3),
    }),
  })
  .transform((candidate) => ({
    ...candidate,
    variant_claims: candidate.variant_claims.map(
      ({ verdict: evaluatorOutcome, ...claim }) => ({
        ...claim,
        evaluatorOutcome,
      }),
    ),
    profile_comparison: {
      ...candidate.profile_comparison,
      profiles: candidate.profile_comparison.profiles.map(
        ({ verdict: evaluatorOutcome, ...profile }) => ({
          ...profile,
          evaluatorOutcome,
        }),
      ),
    },
  }));

/** Keep a display action only when it reproduces the producer comparison key. */
function producerBoundCandidateAction(
  recommendation: z.infer<typeof majorRecommendation>,
): string | null {
  if (typeof recommendation.policy_action !== "string") return null;
  const action = trimProducerWhitespace(recommendation.policy_action);
  if (!action) return null;
  return producerSignature(action) === recommendation.signature ? action : null;
}

/** Read the recorded comparison as a candidate diagnostic, never as approval. */
function comparisonFrom(value: unknown) {
  const parsed = report.safeParse(value);
  if (!parsed.success) return null;
  const decision = parsed.data.decision;
  const sameWhenPresent = <T,>(left: T | undefined, right: T | undefined) =>
    left === undefined || right === undefined || left === right;
  const selectedOutcome = (
    outcome: string | null | undefined,
  ): string | null => {
    const normalized = outcome?.trim().toUpperCase();
    return normalized ? normalized : null;
  };
  const selectedOutcomeValue =
    parsed.data.selected_evaluator_outcome ??
    decision?.selected_evaluator_outcome;
  const selectedOutcomePresent =
    parsed.data.selected_evaluator_outcome !== undefined ||
    decision?.selected_evaluator_outcome !== undefined;
  const selectedEvaluatorOutcome = selectedOutcome(selectedOutcomeValue);
  const selectionBindingStatus =
    parsed.data.selection_binding_status ?? decision?.selection_binding_status;
  const rosterBindingStatus =
    parsed.data.roster_binding_status ?? decision?.roster_binding_status;
  const adjudicationSupportStatus =
    parsed.data.support_status ?? decision?.support_status;
  const adjudicationCompositionStatus =
    parsed.data.composition_status ?? decision?.composition_status;
  const variantCompletionStatus =
    parsed.data.variant_completion_status ??
    decision?.variant_completion_status;
  const selectedVariantId =
    parsed.data.selected_variant_id ?? decision?.selected_variant_id;
  const newSemanticsPresent =
    parsed.data.authority_effect === "none" ||
    parsed.data.roster_binding_status !== undefined ||
    decision?.roster_binding_status !== undefined ||
    selectedOutcomePresent ||
    adjudicationSupportStatus === "references_present" ||
    adjudicationSupportStatus === "not_established";
  const newContractIncomplete =
    newSemanticsPresent &&
    (parsed.data.composition_status === undefined ||
      parsed.data.variant_completion_status === undefined ||
      parsed.data.selection_binding_status === undefined ||
      parsed.data.roster_binding_status === undefined ||
      parsed.data.support_status === undefined ||
      parsed.data.selected_evaluator_outcome === undefined ||
      !decision ||
      decision.status === undefined ||
      decision.composition_status === undefined ||
      decision.variant_completion_status === undefined ||
      decision.selection_binding_status === undefined ||
      decision.roster_binding_status === undefined ||
      decision.support_status === undefined ||
      decision.selected_evaluator_outcome === undefined);
  const outcomeBlocks = ["REJECT", "NEEDS_REVISION", "STOP_BUDGET"].includes(
    selectedEvaluatorOutcome ?? "",
  );
  const supportBlocks =
    adjudicationSupportStatus === "unsupported_claims_present";
  const bindingsReconciled =
    selectionBindingStatus === "reconciled" &&
    rosterBindingStatus === "reconciled";
  const supportEstablished =
    adjudicationSupportStatus === "references_present" ||
    adjudicationSupportStatus === "selected_claims_supported";
  const unresolved =
    !bindingsReconciled ||
    !supportEstablished ||
    selectedEvaluatorOutcome !== "APPROVE";
  const expectedNewStatus =
    supportBlocks || outcomeBlocks
      ? "fail"
      : unresolved
        ? "not_established"
        : variantCompletionStatus === "partial"
          ? "partial"
          : parsed.data.disagreements.length > 0
            ? "contested"
            : "pass";
  const legacyInvalidStatus =
    (parsed.data.status === "pass" &&
      (selectionBindingStatus === "not_established" || supportBlocks)) ||
    (parsed.data.status === "fail" &&
      !outcomeBlocks &&
      !supportBlocks &&
      (adjudicationSupportStatus !== undefined || selectedOutcomePresent));
  const newInvalidStatus =
    newSemanticsPresent && parsed.data.status !== expectedNewStatus;
  const invalidComposition =
    (adjudicationCompositionStatus === "complete" &&
      (variantCompletionStatus === "partial" ||
        selectionBindingStatus === "not_established" ||
        rosterBindingStatus === "not_established" ||
        parsed.data.disagreements.length > 0)) ||
    (adjudicationCompositionStatus === "partial" &&
      variantCompletionStatus !== "partial" &&
      selectionBindingStatus !== "not_established" &&
      rosterBindingStatus !== "not_established") ||
    (adjudicationCompositionStatus === "contested" &&
      parsed.data.disagreements.length === 0);
  if (
    parsed.data.authority_effect !== undefined &&
    parsed.data.authority_effect !== "none"
  ) {
    return null;
  }
  if (
    !sameWhenPresent(
      parsed.data.selection_binding_status,
      decision?.selection_binding_status,
    ) ||
    !sameWhenPresent(
      parsed.data.roster_binding_status,
      decision?.roster_binding_status,
    ) ||
    !sameWhenPresent(parsed.data.support_status, decision?.support_status) ||
    !sameWhenPresent(
      parsed.data.composition_status,
      decision?.composition_status,
    ) ||
    !sameWhenPresent(
      parsed.data.variant_completion_status,
      decision?.variant_completion_status,
    ) ||
    !sameWhenPresent(
      selectedOutcome(parsed.data.selected_evaluator_outcome),
      selectedOutcome(decision?.selected_evaluator_outcome),
    ) ||
    !sameWhenPresent(
      parsed.data.selected_variant_id,
      decision?.selected_variant_id,
    ) ||
    invalidComposition ||
    legacyInvalidStatus ||
    newContractIncomplete ||
    newInvalidStatus
  ) {
    return null;
  }
  const {
    profile_comparison: comparison,
    variant_claims: claims,
    disagreements,
  } = parsed.data;
  const selectionProjectionIncomplete =
    newSemanticsPresent &&
    (parsed.data.selected_variant_id === undefined ||
      decision?.selected_variant_id === undefined ||
      claims.some((claim) => claim.selected_for_workflow === undefined));
  const completionRowsConflict =
    newSemanticsPresent &&
    variantCompletionStatus === "complete" &&
    claims.some((claim) => claim.completion_status === "incomplete");
  const hasWorkflowSelectionMarkers = claims.some(
    (claim) => claim.selected_for_workflow !== undefined,
  );
  const selectedClaims = claims.filter(
    (claim) => claim.selected_for_workflow === true,
  );
  const selectedClaimsById = selectedVariantId
    ? claims.filter((claim) => claim.model_variant_id === selectedVariantId)
    : [];
  const selectedClaim = hasWorkflowSelectionMarkers
    ? selectedClaims[0]
    : selectedClaimsById[0];
  if (
    selectedClaims.length > 1 ||
    selectionProjectionIncomplete ||
    completionRowsConflict ||
    (hasWorkflowSelectionMarkers &&
      selectionBindingStatus === "reconciled" &&
      selectedClaims.length !== 1) ||
    (hasWorkflowSelectionMarkers &&
      selectionBindingStatus === "not_established" &&
      selectedClaims.length > 0) ||
    (selectionBindingStatus === "reconciled" &&
      selectedVariantId !== undefined &&
      selectedClaimsById.length !== 1) ||
    (selectedClaim !== undefined &&
      selectedVariantId !== undefined &&
      selectedClaim.model_variant_id !== selectedVariantId) ||
    (newSemanticsPresent &&
      selectionBindingStatus === "reconciled" &&
      selectedClaim === undefined) ||
    (selectedOutcomePresent &&
      selectionBindingStatus === "reconciled" &&
      selectedClaim !== undefined &&
      selectedOutcome(selectedClaim.evaluatorOutcome) !==
        selectedEvaluatorOutcome)
  ) {
    return null;
  }
  const profiles = new Set<string>();
  const models = new Set<string>();
  const seen = new Set<string>();
  const accountedClaims = new Set<(typeof claims)[number]>();
  const evaluatorOutcomes = new Set<string>();
  const recommendationsByProfileId = new Map<
    (typeof comparison.profiles)[number]["profile_id"],
    (typeof claims)[number]["major_recommendations"]
  >();
  let incomplete = false;
  for (const profile of comparison.profiles) {
    if (profiles.has(profile.profile_id) || models.has(profile.model_id))
      return null;
    profiles.add(profile.profile_id);
    models.add(profile.model_id);
    const matching = claims.filter((v) => v.model === profile.model_id);
    const claim = matching[0];
    if (
      !claim &&
      matching.length === 0 &&
      profile.outcome === "missing" &&
      !profile.model_variant_id &&
      !profile.evaluatorOutcome &&
      !profile.bundle_ref
    ) {
      incomplete = true;
      continue;
    }
    if (
      matching.length > 1 &&
      rosterBindingStatus === "not_established" &&
      profile.outcome === "duplicate_variant_rows" &&
      !profile.model_variant_id &&
      !profile.evaluatorOutcome &&
      !profile.bundle_ref &&
      profile.bundle_readback === "not_established"
    ) {
      for (const duplicateClaim of matching)
        accountedClaims.add(duplicateClaim);
      incomplete = true;
      continue;
    }
    if (
      !claim ||
      matching.length !== 1 ||
      claim.model_variant_id !== profile.model_variant_id ||
      claim.variant_ref.model_variant_id !== claim.model_variant_id ||
      claim.variant_ref.trinity_bundle_ref !==
        profile.bundle_ref?.artifact_id ||
      (seen.has(claim.model_variant_id) &&
        rosterBindingStatus !== "not_established") ||
      claim.status !== profile.outcome ||
      (claim.evaluatorOutcome?.toUpperCase() ?? null) !==
        profile.evaluatorOutcome
    )
      return null;
    if (rosterBindingStatus !== "not_established") {
      recommendationsByProfileId.set(
        profile.profile_id,
        claim.major_recommendations,
      );
    }
    if (seen.has(claim.model_variant_id)) incomplete = true;
    seen.add(claim.model_variant_id);
    accountedClaims.add(claim);
    if (profile.evaluatorOutcome)
      evaluatorOutcomes.add(profile.evaluatorOutcome);
    if (
      profile.outcome !== "completed" ||
      !profile.evaluatorOutcome ||
      !["APPROVE", "REJECT", "NEEDS_REVISION"].includes(
        profile.evaluatorOutcome,
      ) ||
      profile.bundle_readback !== "matched" ||
      profile.bundle_ref?.kind !== "ir.trinity_bundle" ||
      profile.bundle_ref.media_type !== "application/json" ||
      !profile.bundle_ref.manifest_profile_sha256
    )
      incomplete = true;
  }
  if (accountedClaims.size !== claims.length) return null;
  // Preserve a stricter owner classification. Never upgrade a partial record.
  const actions = new Set(
    claims
      .filter((v) => v.major_recommendations.length > 0)
      .map((v) =>
        JSON.stringify(
          [
            ...new Set(v.major_recommendations.map((item) => item.signature)),
          ].sort(),
        ),
      ),
  );
  const differentActions = actions.size > 1;
  if (differentActions !== disagreements.length > 0) return null;
  const contested = evaluatorOutcomes.size > 1 || differentActions;
  if (
    comparison.status !== "partial" &&
    (incomplete || (comparison.status === "contested") !== contested)
  )
    return null;
  if (
    parsed.data.status === "pass" &&
    adjudicationCompositionStatus === "complete" &&
    (comparison.status === "partial" || incomplete)
  ) {
    return null;
  }
  return {
    ...comparison,
    profiles: comparison.profiles.map((profile) => ({
      ...profile,
      majorRecommendations: (
        recommendationsByProfileId.get(profile.profile_id) ?? []
      ).map((recommendation) => ({
        policyAction: producerBoundCandidateAction(recommendation),
      })),
    })),
    adjudicationStatus: parsed.data.status,
    adjudicationCompositionStatus,
    variantCompletionStatus,
    selectionBindingStatus,
    rosterBindingStatus,
    supportStatus: adjudicationSupportStatus ?? null,
    selectedEvaluatorOutcome,
    selectedVariantId,
    decisionStatus: decision?.status ?? null,
    hasMajorRecommendationDisagreement: disagreements.length > 0,
    blocked:
      supportBlocks ||
      (parsed.data.status === "fail" &&
        adjudicationSupportStatus === undefined &&
        !outcomeBlocks),
  };
}

export function ProfileComparisonView({ preview }: { preview: unknown }) {
  const { t } = useI18n();
  const comparison = comparisonFrom(preview);
  if (!comparison) {
    return (
      <p role="status">{t("pages.artifacts.profileComparison.unavailable")}</p>
    );
  }
  return (
    <section
      className="border-line space-y-3 rounded-xl border p-4"
      data-testid="artifact-profile-comparison"
      data-comparison-status={comparison.status}
      data-adjudication-status={comparison.adjudicationStatus}
      data-adjudication-composition-status={
        comparison.adjudicationCompositionStatus ?? undefined
      }
      data-variant-completion-status={
        comparison.variantCompletionStatus ?? undefined
      }
      data-selection-binding-status={
        comparison.selectionBindingStatus ?? undefined
      }
      data-roster-binding-status={comparison.rosterBindingStatus ?? undefined}
      data-selected-evaluator-outcome={
        comparison.selectedEvaluatorOutcome ?? undefined
      }
      data-selected-variant-id={comparison.selectedVariantId ?? undefined}
      data-adjudication-decision-status={comparison.decisionStatus ?? undefined}
      data-support-status={comparison.supportStatus ?? undefined}
    >
      <h3 className="font-semibold">
        {t(`pages.artifacts.profileComparison.${comparison.status}`)}
      </h3>
      <p className="text-muted text-sm">
        {t("pages.artifacts.profileComparison.scope")}
      </p>
      {comparison.blocked ? (
        <p role="status">{t("pages.artifacts.profileComparison.blocked")}</p>
      ) : null}
      {comparison.adjudicationStatus === "not_established" ? (
        <p role="status">
          {t("pages.artifacts.profileComparison.unavailable")}
        </p>
      ) : null}
      {comparison.adjudicationCompositionStatus === "partial" &&
      comparison.status !== "partial" ? (
        <p role="status">{t("pages.artifacts.profileComparison.partial")}</p>
      ) : null}
      {comparison.adjudicationCompositionStatus === "contested" &&
      comparison.status !== "contested" ? (
        <p role="status">{t("pages.artifacts.profileComparison.contested")}</p>
      ) : null}
      <ol className="list-decimal space-y-2 pl-5">
        {comparison.profiles.map((profile) => (
          <li
            key={profile.profile_id}
            className="text-sm break-all"
            data-testid="artifact-profile-comparison-row"
          >
            <span className="font-semibold">{profile.profile_id}</span> ·{" "}
            {profile.model_id}
            <p>
              {profile.outcome}
              {profile.evaluatorOutcome ? ` · ${profile.evaluatorOutcome}` : ""}
            </p>
            {profile.majorRecommendations.length > 0 ? (
              <div className="mt-1 space-y-1">
                {profile.majorRecommendations.map((recommendation, index) => (
                  <p key={`${profile.profile_id}-recommendation-${index}`}>
                    {recommendation.policyAction ? (
                      <>
                        <span className="font-semibold">
                          {t(
                            "pages.artifacts.profileComparison.candidateAction",
                          )}
                          :
                        </span>{" "}
                        {recommendation.policyAction}
                      </>
                    ) : (
                      <span className="text-muted">
                        {t(
                          "pages.artifacts.profileComparison.candidateActionUnavailable",
                        )}
                      </span>
                    )}
                  </p>
                ))}
              </div>
            ) : (
              <p className="text-muted">
                {t(
                  "pages.artifacts.profileComparison.candidateActionUnavailable",
                )}
              </p>
            )}
            {profile.outcome !== "completed" ||
            profile.bundle_readback !== "matched" ? (
              <p className="text-muted">
                {t("pages.artifacts.profileComparison.retry")}
              </p>
            ) : null}
          </li>
        ))}
      </ol>
      {comparison.hasMajorRecommendationDisagreement ? (
        <p className="text-muted text-sm">
          {t("pages.artifacts.profileComparison.disagreementReason")}
        </p>
      ) : null}
    </section>
  );
}
