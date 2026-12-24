import { z } from "zod";

import { useI18n } from "@/shared/i18n/LocaleProvider";
import { coreArtifactRefSchema } from "@/shared/lib/domain/evidence";

const id = z.string().trim().min(1);
const variant = z.object({
  model_variant_id: id,
  model: id,
  variant_ref: z.object({
    model_variant_id: id,
    trinity_bundle_ref: id.optional(),
  }),
  major_recommendations: z.array(z.object({ signature: id })),
  status: id,
  verdict: id.nullable(),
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
const report = z.object({
  schema_version: z.literal("policyos.scientist.llm_model_adjudication.v1"),
  status: z.enum(["pass", "fail"]),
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
});

/** Read the recorded comparison as a candidate diagnostic, never as approval. */
function comparisonFrom(value: unknown) {
  const parsed = report.safeParse(value);
  if (!parsed.success) return null;
  const {
    profile_comparison: comparison,
    variant_claims: claims,
    disagreements,
  } = parsed.data;
  const profiles = new Set<string>();
  const models = new Set<string>();
  const seen = new Set<string>();
  const verdicts = new Set<string>();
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
      profile.outcome === "missing" &&
      !profile.model_variant_id &&
      !profile.verdict &&
      !profile.bundle_ref
    ) {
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
      seen.has(claim.model_variant_id) ||
      claim.status !== profile.outcome ||
      (claim.verdict?.toUpperCase() ?? null) !== profile.verdict
    )
      return null;
    seen.add(claim.model_variant_id);
    if (profile.verdict) verdicts.add(profile.verdict);
    if (
      profile.outcome !== "completed" ||
      !profile.verdict ||
      !["APPROVE", "REJECT", "NEEDS_REVISION"].includes(profile.verdict) ||
      profile.bundle_readback !== "matched" ||
      profile.bundle_ref?.kind !== "ir.trinity_bundle" ||
      profile.bundle_ref.media_type !== "application/json" ||
      !profile.bundle_ref.manifest_profile_sha256
    )
      incomplete = true;
  }
  if (seen.size !== claims.length) return null;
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
  const contested = verdicts.size > 1 || differentActions;
  if (
    comparison.status !== "partial" &&
    (incomplete || (comparison.status === "contested") !== contested)
  )
    return null;
  return { ...comparison, blocked: parsed.data.status === "fail" };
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
      <ol className="list-decimal space-y-2 pl-5">
        {comparison.profiles.map((profile) => (
          <li key={profile.profile_id} className="text-sm break-all">
            <span className="font-semibold">{profile.profile_id}</span> ·{" "}
            {profile.model_id}
            <p>
              {profile.outcome}
              {profile.verdict ? ` · ${profile.verdict}` : ""}
            </p>
            {profile.outcome !== "completed" ||
            profile.bundle_readback !== "matched" ? (
              <p className="text-muted">
                {t("pages.artifacts.profileComparison.retry")}
              </p>
            ) : null}
          </li>
        ))}
      </ol>
    </section>
  );
}
