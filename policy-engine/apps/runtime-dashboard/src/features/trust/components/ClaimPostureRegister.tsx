import { useMemo } from "react";

import type {
  ClaimPostureAudience,
  ClaimPostureRegister as ClaimPostureRegisterArtifact,
  ClaimPostureRow,
} from "../domain/posture";
import { useOptionalTrustCopy, type TrustCopyKey } from "../copy/useTrustCopy";

type ClaimPostureRegisterProps = Readonly<{
  audience: Exclude<ClaimPostureAudience, "MACHINE">;
  register: ClaimPostureRegisterArtifact;
}>;

function nullableMarker(value: string | null) {
  return { "data-null": value === null ? "true" : "false" };
}

const CLAIM_STATE_COPY_KEYS: Readonly<
  Record<ClaimPostureRow["effective_state"], TrustCopyKey>
> = {
  blocked: "stateBlocked",
  planned: "statePlanned",
  supported: "stateSupported",
};

const SUBJECT_COPY_KEYS: Readonly<Record<string, TrustCopyKey>> = {
  system_identity: "subjectSystemIdentity",
  universal_custody_commitment: "subjectUniversalCustody",
  historical_internal_accessibility_pre_audit: "subjectHistoricalAccessibility",
  current_accessibility_conformance: "subjectCurrentAccessibility",
  external_accessibility_certification: "subjectExternalAccessibility",
  grounded_performance: "subjectGroundedPerformance",
  future_provider_model_selection: "subjectFutureProviderSelection",
};

const REASON_COPY_KEYS: Readonly<Record<string, TrustCopyKey>> = {
  "DS11-OWNER-NOT-ESTABLISHED": "reasonOwnerUnknown",
  "DS11-PLANNED-CLOSURE-SIGNAL-MISSING": "reasonClosureMissing",
  "DS11-GATE-PREDICATE-NOT-ESTABLISHED": "reasonGateNotEstablished",
  "DS11-SOURCE-RUNTIME-BOUND": "reasonRuntimeBound",
  "DS11-SOURCE-DERIVATION-DISAGREEMENT": "reasonSourcesDisagree",
  "DS11-AUTHORITY-PURPOSE-DENIED": "reasonUseNotAllowed",
  "DS11-GATE-PREDICATE-SET-INCOMPLETE": "reasonConditionsIncomplete",
  "DS11-JURISDICTION-NOT-ESTABLISHED": "reasonJurisdictionUnknown",
  "DS11-SOURCE-CONTENT-NOT-BOUND": "reasonSourceNotBound",
  "DS11-REVIEW-MISSING": "reasonReviewMissing",
  "DS11-EVIDENCE-NOT-INDEPENDENTLY-BOUND": "reasonEvidenceNotIndependent",
  "DS11-IDENTITY-BOUNDARY-NOT-ESTABLISHED": "reasonIdentityUnknown",
  "DS11-SOURCE-BLOCKER-PRESENT": "reasonSourceBlocked",
  "DS11-REVIEW-MISSING-OR-STALE": "reasonReviewStale",
};

/** Render artifact-owned posture rows without enumerating claim subjects. */
export function ClaimPostureRegister({
  audience,
  register,
}: ClaimPostureRegisterProps) {
  const { tTrust, tTrustAudience } = useOptionalTrustCopy();
  const groupsByClaim = useMemo(() => {
    const memberships = new Map<string, string[]>();
    for (const group of register.projection_groups) {
      for (const claimId of group.claim_ids) {
        const groups = memberships.get(claimId) ?? [];
        groups.push(group.group_id);
        memberships.set(claimId, groups);
      }
    }
    return memberships;
  }, [register.projection_groups]);
  const publicClaims = register.claims.filter((claim) =>
    claim.audiences.includes("PUBLIC"),
  );

  return (
    <section
      aria-labelledby="trust-posture-register-title"
      data-testid="trust-posture-register"
      className="space-y-5"
    >
      <div>
        <p className="text-xs font-semibold tracking-[0.18em] text-[var(--slate)] uppercase">
          {tTrust("registerEyebrow")}
        </p>
        <h2
          id="trust-posture-register-title"
          className="mt-1 text-2xl font-bold text-[var(--ink)]"
        >
          {tTrust("registerTitle")}
        </h2>
        <p className="mt-2 max-w-3xl text-sm text-[var(--slate)]">
          {tTrust("registerFrame")}
        </p>
      </div>

      <ol className="space-y-4" data-trust-claim-list>
        {publicClaims.map((row) => {
          const subjectCopyKey =
            row.subject === null ? undefined : SUBJECT_COPY_KEYS[row.subject];
          const stateCopyKey = CLAIM_STATE_COPY_KEYS[row.effective_state];
          return (
            <li
              key={row.claim_id}
              data-claim-id={row.claim_id}
              data-trust-claim-row
              className="rounded-[var(--radius-lg)] border border-[var(--line)] bg-[var(--paper)] p-5 shadow-sm"
            >
              <div data-trust-claim-bearing>
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="text-xs font-semibold text-[var(--slate)]">
                      {tTrust("claimTopicLabel")}
                    </p>
                    <h3 className="mt-1 text-base font-semibold break-words text-[var(--ink)]">
                      {tTrust(subjectCopyKey ?? "claimNotDescribed")}
                    </h3>
                  </div>
                  <div className="shrink-0">
                    <p className="text-xs font-semibold text-[var(--slate)]">
                      {tTrust("claimStateLabel")}
                    </p>
                    <span className="mt-1 inline-block rounded-[var(--radius-pill)] border border-[var(--line)] px-3 py-1 text-xs font-bold">
                      {tTrust(stateCopyKey)}
                    </span>
                  </div>
                </div>

                <div className="mt-3">
                  <p className="text-xs font-semibold text-[var(--slate)]">
                    {tTrust("audiencesLabel")}
                  </p>
                  <ul className="mt-1 flex flex-wrap gap-2">
                    {row.audiences.map((value) => (
                      <li
                        key={`${row.claim_id}:audience:${value}`}
                        className="rounded bg-[var(--canvas)] px-2 py-1 text-xs"
                      >
                        {value === "MACHINE"
                          ? tTrust("audienceMachine")
                          : tTrustAudience(value)}
                      </li>
                    ))}
                  </ul>
                </div>

                <section className="mt-4">
                  <h4 className="text-xs font-bold tracking-wide text-[var(--ink)] uppercase">
                    {tTrust("limitationsLabel")}
                  </h4>
                  {row.limitations.length > 0 ? (
                    <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--slate)]">
                      {row.limitations.map((limitation, index) => (
                        <li
                          key={`${row.claim_id}:limitation:${index}`}
                          data-trust-limitation
                        >
                          {limitation}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="mt-1 text-sm text-[var(--slate)]">
                      {tTrust("noneDeclared")}
                    </p>
                  )}
                </section>

                <section className="mt-4">
                  <h4 className="text-xs font-bold tracking-wide text-[var(--ink)] uppercase">
                    {tTrust("blockersLabel")}
                  </h4>
                  {row.blocker_codes.length > 0 ? (
                    <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-[var(--slate)]">
                      {row.blocker_codes.map((blocker, index) => (
                        <li key={`${row.claim_id}:reason:${index}`}>
                          {tTrust(
                            REASON_COPY_KEYS[blocker] ?? "unknownReasonCode",
                          )}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="mt-1 text-sm text-[var(--slate)]">
                      {tTrust("noneDeclared")}
                    </p>
                  )}
                </section>

                <dl className="mt-4 grid gap-2 text-sm sm:grid-cols-3">
                  <div>
                    <dt className="font-semibold">{tTrust("reviewOnLabel")}</dt>
                    <dd data-trust-review-on {...nullableMarker(row.review_on)}>
                      {row.review_on ?? tTrust("notEstablished")}
                    </dd>
                  </div>
                  <div>
                    <dt className="font-semibold">
                      {tTrust("reviewDueLabel")}
                    </dt>
                    <dd
                      data-trust-review-due
                      {...nullableMarker(row.review_due)}
                    >
                      {row.review_due ?? tTrust("notEstablished")}
                    </dd>
                  </div>
                  <div>
                    <dt className="font-semibold">
                      {tTrust("sourceAsOfLabel")}
                    </dt>
                    <dd
                      data-trust-source-as-of
                      {...nullableMarker(row.source_as_of)}
                    >
                      {row.source_as_of ?? tTrust("notEstablished")}
                    </dd>
                  </div>
                </dl>

                <section className="mt-4">
                  <h4 className="text-xs font-bold tracking-wide text-[var(--ink)] uppercase">
                    {tTrust("sourcesLabel")}
                  </h4>
                  <ol className="mt-2 space-y-2">
                    {row.source_bindings.map((binding, index) => (
                      <li
                        key={`${row.claim_id}:source:${index}`}
                        data-trust-source
                        className="rounded border border-[var(--line)] p-3 text-xs"
                      >
                        <p className="font-mono break-all">
                          <span data-trust-source-path>
                            {binding.coordinate.path}
                          </span>
                          :
                          <span data-trust-source-line>
                            {binding.coordinate.line}
                          </span>
                          :
                          <span data-trust-source-column>
                            {binding.coordinate.column}
                          </span>
                        </p>
                        <p className="mt-1 text-[var(--slate)]">
                          <span
                            data-trust-source-symbol
                            {...nullableMarker(binding.coordinate.symbol)}
                          >
                            {binding.coordinate.symbol ??
                              tTrust("notEstablished")}
                          </span>{" "}
                          ·{" "}
                          <span data-trust-source-field>
                            {binding.coordinate.field_name}
                          </span>{" "}
                          ·{" "}
                          <span data-trust-source-use>
                            {binding.coordinate.use_kind}
                          </span>{" "}
                          ·{" "}
                          <span data-trust-source-resolution>
                            {binding.resolution}
                          </span>{" "}
                          ·{" "}
                          <span data-trust-source-state>
                            {binding.source_state}
                          </span>
                        </p>
                        <p className="mt-1 text-[var(--slate)]">
                          <span
                            data-trust-source-subject
                            {...nullableMarker(binding.subject)}
                          >
                            {binding.subject ?? tTrust("notEstablished")}
                          </span>{" "}
                          ·{" "}
                          <span
                            data-trust-source-review-on
                            {...nullableMarker(binding.review_on)}
                          >
                            {binding.review_on ?? tTrust("notEstablished")}
                          </span>{" "}
                          ·{" "}
                          <span
                            data-trust-source-review-due
                            {...nullableMarker(binding.review_due)}
                          >
                            {binding.review_due ?? tTrust("notEstablished")}
                          </span>
                        </p>
                      </li>
                    ))}
                  </ol>
                </section>

                <details
                  className="mt-4 rounded border border-[var(--line)] p-3"
                  data-trust-technical-details
                  open
                >
                  <summary className="cursor-pointer text-sm font-semibold">
                    {tTrust("technicalDetailsLabel")}
                  </summary>
                  <dl className="mt-3 grid gap-2 text-xs sm:grid-cols-2">
                    <div>
                      <dt className="font-semibold">
                        {tTrust("claimIdLabel")}
                      </dt>
                      <dd
                        className="font-mono break-all select-text"
                        data-trust-claim-id
                      >
                        {row.claim_id}
                      </dd>
                    </div>
                    <div>
                      <dt className="font-semibold">
                        {tTrust("claimTopicLabel")} ·{" "}
                        {tTrust("sourceTopicCodeLabel")}
                      </dt>
                      <dd
                        className="font-mono break-all"
                        data-trust-subject
                        {...nullableMarker(row.subject)}
                      >
                        {row.subject ?? tTrust("notEstablished")}
                      </dd>
                    </div>
                    <div>
                      <dt className="font-semibold">
                        {tTrust("claimStateLabel")} · {tTrust("stateCodeLabel")}
                      </dt>
                      <dd className="font-mono" data-trust-effective-state>
                        {row.effective_state}
                      </dd>
                    </div>
                    <div>
                      <dt className="font-semibold">
                        {tTrust("audiencesLabel")} ·{" "}
                        {tTrust("audienceCodesLabel")}
                      </dt>
                      <dd className="font-mono break-all">
                        {row.audiences.join(", ")}
                      </dd>
                    </div>
                    <div className="sm:col-span-2">
                      <dt className="font-semibold">
                        {tTrust("reasonCodesLabel")}
                      </dt>
                      {row.blocker_codes.length > 0 ? (
                        <dd>
                          <ul className="mt-1 flex flex-wrap gap-2">
                            {row.blocker_codes.map((blocker, index) => (
                              <li
                                key={`${row.claim_id}:reason-code:${index}`}
                                className="rounded bg-[var(--canvas)] px-2 py-1 font-mono break-all"
                              >
                                <span>
                                  {tTrust(
                                    REASON_COPY_KEYS[blocker] ??
                                      "unknownReasonCode",
                                  )}
                                </span>
                                {": "}
                                <code data-trust-blocker>{blocker}</code>
                              </li>
                            ))}
                          </ul>
                        </dd>
                      ) : (
                        <dd className="mt-1 text-[var(--slate)]">
                          {tTrust("noneDeclared")}
                        </dd>
                      )}
                    </div>
                  </dl>
                </details>
              </div>

              <p className="mt-3 text-xs text-[var(--slate)]">
                {tTrust("groupsLabel")}:{" "}
                {groupsByClaim.get(row.claim_id)?.join(", ") ?? ""}
              </p>

              {audience !== "PUBLIC" ? (
                <details className="mt-4" data-trust-evidence-detail open>
                  <summary className="cursor-pointer text-sm font-semibold">
                    {tTrust("evidenceDetailLabel")}
                  </summary>
                  <div
                    className="mt-2 space-y-2 text-xs break-all text-[var(--slate)]"
                    data-trust-evidence-values
                  >
                    <p>{row.authoritative_for.join(", ")}</p>
                    <p>{row.may_not_use_for.join(", ")}</p>
                    {row.source_bindings.flatMap((binding, bindingIndex) =>
                      binding.evidence_bindings.map(
                        (evidence, evidenceIndex) => (
                          <p
                            key={`${row.claim_id}:${bindingIndex}:${evidenceIndex}:${evidence.ref}`}
                          >
                            {evidence.ref} · {evidence.establishment_class} ·{" "}
                            {evidence.verifier_ref}
                          </p>
                        ),
                      ),
                    )}
                  </div>
                </details>
              ) : null}
            </li>
          );
        })}
      </ol>
    </section>
  );
}
