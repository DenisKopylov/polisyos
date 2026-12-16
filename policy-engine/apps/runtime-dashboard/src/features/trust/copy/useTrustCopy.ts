import { useI18n, useOptionalI18n } from "@/shared/i18n/LocaleProvider";

/** Complete locale-leaf denominator owned by the `/trust` surface. */
export const TRUST_COPY_KEYS = [
  "accessibilityFrame",
  "accessibilityTitle",
  "antiRolesTitle",
  "asOfLabel",
  "audienceCodesLabel",
  "audienceMachine",
  "audiencesLabel",
  "basisCurrentnessUnknown",
  "blockersLabel",
  "claimIdLabel",
  "claimNotDescribed",
  "claimStateLabel",
  "claimTopicLabel",
  "currentnessLabel",
  "detailControlLabel",
  "downloadMachine",
  "evidenceDetailLabel",
  "eyebrow",
  "groupsLabel",
  "identitySourceLabel",
  "identityTitle",
  "limitationsLabel",
  "loading",
  "methodologyFrame",
  "methodologyTitle",
  "noneDeclared",
  "notEstablished",
  "pageFrame",
  "payloadLabel",
  "publicSummary",
  "reasonClosureMissing",
  "reasonCodesLabel",
  "reasonConditionsIncomplete",
  "reasonEvidenceNotIndependent",
  "reasonGateNotEstablished",
  "reasonIdentityUnknown",
  "reasonJurisdictionUnknown",
  "reasonOwnerUnknown",
  "reasonReviewMissing",
  "reasonReviewStale",
  "reasonRuntimeBound",
  "reasonSourceBlocked",
  "reasonSourceNotBound",
  "reasonSourcesDisagree",
  "reasonUseNotAllowed",
  "registerEyebrow",
  "registerFrame",
  "registerTitle",
  "reviewDueLabel",
  "reviewerDetails",
  "reviewOnLabel",
  "ruleLabel",
  "schemaLabel",
  "sourceAsOfLabel",
  "sourceSetLabel",
  "sourceTopicCodeLabel",
  "sourcesLabel",
  "stateBlocked",
  "stateCodeLabel",
  "statePlanned",
  "stateSupported",
  "subjectCurrentAccessibility",
  "subjectExternalAccessibility",
  "subjectFutureProviderSelection",
  "subjectGroundedPerformance",
  "subjectHistoricalAccessibility",
  "subjectSystemIdentity",
  "subjectUniversalCustody",
  "technicalDetailsLabel",
  "timeReasonCodeLabel",
  "title",
  "unknownReasonCode",
  "unavailableFrame",
  "unavailableTitle",
] as const;

export const TRUST_AUDIENCE_KEYS = ["PUBLIC", "REVIEWER", "EXPERT"] as const;

export type TrustCopyKey = (typeof TRUST_COPY_KEYS)[number];
export type TrustAudienceKey = (typeof TRUST_AUDIENCE_KEYS)[number];

type Translate = (path: string) => string;

function bindTrustCopy(t: Translate) {
  return {
    tTrust: (key: TrustCopyKey) => t(`trust.${key}`),
    tTrustAudience: (audience: TrustAudienceKey) =>
      t(`trust.audience.${audience}`),
  };
}

/** Resolve only the audited `/trust` namespace from the active locale catalog. */
export function useTrustCopy() {
  return bindTrustCopy(useI18n().t);
}

/** Optional-provider variant for bounded embedded trust-register consumers. */
export function useOptionalTrustCopy() {
  return bindTrustCopy(useOptionalI18n().t);
}
