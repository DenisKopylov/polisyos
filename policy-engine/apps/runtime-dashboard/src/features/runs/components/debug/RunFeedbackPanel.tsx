import { useEffect, useRef, useState } from "react";
import { Button } from "@polisyos/atlas-ui";

import { readRunFeedback } from "@/features/runs/api/runFeedbackSnapshot";
import { useI18n } from "@/shared/i18n/LocaleProvider";

function reasonLabel(reason: string) {
  if (/^superseded_by:.+/.test(reason)) return "superseded_by";
  if (/^epoch_validity_batch_pending:.+/.test(reason))
    return "epoch_validity_batch_pending";
  switch (reason) {
    case "legacy_packet_missing_validity_envelope":
    case "institutional_harm_withdrawal_requires_owner_review":
    case "verified_institutional_harm_signal_requires_owner_review":
    case "unverified_institutional_harm_signal_warning_only":
    case "institutional_event_intake_coverage_limited":
    case "completed_hte_dependency_basis_not_established":
    case "completed_hte_selection_status_not_established":
      return reason;
    default:
      return "other";
  }
}

type Snapshot = Awaited<ReturnType<typeof readRunFeedback>>;
type Read = { attempt: number; snapshot: Snapshot | null };

/** Consent and measured feedback are separate facts, observed at one explicit read. */
export default function RunFeedbackPanel({ runId }: { runId: string }) {
  return <FeedbackRead key={runId} runId={runId} />;
}

function FeedbackRead({ runId }: { runId: string }) {
  const { t } = useI18n();
  const [attempt, setAttempt] = useState(0);
  const [read, setRead] = useState<Read | null>(null);
  const revokedConsentIdentities = useRef(new Set<string>());
  useEffect(() => {
    if (!attempt) return;
    const controller = new AbortController();
    const finish = (snapshot: Snapshot | null) => {
      if (controller.signal.aborted) return;
      if (
        snapshot?.consentRecordIdentity &&
        snapshot.consent !== "revoked" &&
        revokedConsentIdentities.current.has(snapshot.consentRecordIdentity)
      ) {
        setRead({ attempt, snapshot: null });
        return;
      }
      if (snapshot?.consent === "revoked" && snapshot.consentRecordIdentity) {
        // The same immutable consent record cannot become active again.
        revokedConsentIdentities.current.add(snapshot.consentRecordIdentity);
      }
      setRead({ attempt, snapshot });
    };
    void readRunFeedback(runId, controller.signal).then(finish, () =>
      finish(null),
    );
    return () => controller.abort();
  }, [runId, attempt]);

  const pending = attempt > 0 && read?.attempt !== attempt;
  const snapshot = pending ? null : read?.snapshot;
  return (
    <section
      className="border-line space-y-3 rounded-lg border p-4"
      aria-labelledby="run-feedback-heading"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="font-semibold" id="run-feedback-heading">
          {t("pages.runs.feedback.title")}
        </h2>
        <Button
          type="button"
          size="sm"
          disabled={pending}
          onClick={() => setAttempt((n) => n + 1)}
        >
          {t("pages.runs.feedback.read")}
        </Button>
      </div>
      {pending && <p role="status">{t("common.loading")}</p>}
      {!pending && read && !snapshot && (
        <p role="alert">{t("pages.runs.feedback.unavailable")}</p>
      )}
      {snapshot && (
        <div role="status" className="space-y-3 text-sm">
          <dl className="grid gap-3 sm:grid-cols-2">
            <div>
              <dt className="text-muted">{t("pages.runs.feedback.asOf")}</dt>
              <dd className="break-words">
                <time dateTime={snapshot.asOf}>{snapshot.asOf}</time>
              </dd>
            </div>
            <div>
              <dt className="text-muted">{t("pages.runs.feedback.checked")}</dt>
              <dd className="break-words">
                {snapshot.lastChecked ? (
                  <time dateTime={snapshot.lastChecked}>
                    {snapshot.lastChecked}
                  </time>
                ) : (
                  t("pages.runs.feedback.noCheck")
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted">{t("pages.runs.feedback.result")}</dt>
              <dd>{t(`pages.runs.feedback.results.${snapshot.status}`)}</dd>
            </div>
            <div>
              <dt className="text-muted">{t("pages.runs.feedback.consent")}</dt>
              <dd>{t(`pages.runs.feedback.states.${snapshot.consent}`)}</dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.feedback.subscription")}
              </dt>
              <dd>
                {t(
                  `pages.runs.feedback.subscriptionStates.${snapshot.subscriptionStatus}`,
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted">
                {t("pages.runs.feedback.nextReview")}
              </dt>
              <dd>
                {snapshot.nextReviewAt ? (
                  <time dateTime={snapshot.nextReviewAt}>
                    {snapshot.nextReviewAt}
                  </time>
                ) : (
                  t("pages.runs.feedback.noReviewScheduled")
                )}
              </dd>
            </div>
            <div>
              <dt className="text-muted">{t("pages.runs.feedback.basis")}</dt>
              <dd className="break-words">
                {snapshot.invalidReport && (
                  <div>{t("pages.runs.feedback.invalidReport")}</div>
                )}
                {snapshot.reasons.length
                  ? [...new Set(snapshot.reasons.map(reasonLabel))]
                      .map((reason) =>
                        t(`pages.runs.feedback.reasons.${reason}`),
                      )
                      .join(" ")
                  : !snapshot.invalidReport &&
                    t("pages.runs.feedback.basisUnknown")}
              </dd>
            </div>
            <div>
              <dt className="text-muted">{t("pages.runs.feedback.next")}</dt>
              <dd>
                {snapshot.actions.length
                  ? snapshot.actions
                      .map((action) =>
                        t(`pages.runs.feedback.actions.${action}`),
                      )
                      .join(" · ")
                  : t("pages.runs.feedback.noAction")}
              </dd>
            </div>
          </dl>
          <p className="text-muted">{t("pages.runs.feedback.limits")}</p>
        </div>
      )}
    </section>
  );
}
