import { runtimeApiClient } from "@/api/client";
import { createRuntimeApiError } from "@/api/http";
import { runFeedbackSnapshotSchema } from "@/api/validators";

/** Read the selected run once, without storing or projecting the raw case record. */
export async function readRunFeedback(runId: string, signal: AbortSignal) {
  const { data, error, response } = await runtimeApiClient.GET(
    "/api/v1/debug/runs/{run_id}/feedback",
    { params: { path: { run_id: runId } }, signal, cache: "no-store" },
  );
  if (error || !response.ok || !data) {
    throw createRuntimeApiError(response, error, "Run feedback unavailable");
  }
  const { meta, feedback } = runFeedbackSnapshotSchema.parse(data);
  if (feedback.run_id !== runId) throw new Error("Feedback run mismatch");
  const packet = feedback.decision_packet_ref;
  const consent = feedback.decision_validity?.lifecycle.monitoring_consent;
  const consentRecordIdentity = consent
    ? JSON.stringify([
        consent.consent_record_ref.artifact_id,
        consent.consent_record_ref.kind,
        consent.consent_record_ref.media_type,
        consent.consent_record_ref.manifest_profile_sha256,
      ])
    : null;
  if (consent) {
    const bound = consent.terms.decision_packet_ref;
    if (
      !packet ||
      bound.artifact_id !== packet.artifact_id ||
      bound.manifest_profile_sha256 !== packet.manifest_profile_sha256 ||
      bound.kind !== packet.kind ||
      bound.media_type !== packet.media_type
    ) {
      throw new Error("Monitoring consent belongs to another decision");
    }
    // The server selects the state. Do not infer an active subscription from a job or budget.
    if (
      (consent.status === "revoked") !==
        Boolean(consent.revocation_record_ref) ||
      (consent.status === "scheduled" && !consent.cost_assessment_ref) ||
      (consent.status === "approved_pending_cost" &&
        consent.cost_assessment_ref) ||
      (consent.status === "expired" &&
        Date.parse(consent.terms.expires_at) > Date.parse(meta.generated_at))
    ) {
      throw new Error("Inconsistent monitoring consent record");
    }
  }
  // Metadata is stamped just after the service reads consent. Preserve the other
  // facts if expiry intervenes, but never carry a pre-expiry state forward.
  const expiryReached =
    consent &&
    (consent.status === "scheduled" ||
      consent.status === "approved_pending_cost") &&
    Date.parse(consent.terms.expires_at) <= Date.parse(meta.generated_at);
  const actions = feedback.readout.next_actions.filter((action) =>
    [
      "evaluate_feedback",
      "review_reissue_plan",
      "authorize_reissue",
      "review_source_basis",
    ].includes(action),
  );
  return {
    reasons:
      feedback.decision_validity?.reasons.filter((reason) => reason.trim()) ??
      [],
    invalidReport: feedback.readout.limitations.includes(
      "monitoring_report_lineage_not_established",
    ),
    actions,
    asOf: meta.generated_at,
    status: feedback.readout.status,
    subscriptionStatus: feedback.readout.monitoring_subscription_status,
    lastChecked: feedback.readout.last_checked_at,
    nextReviewAt: feedback.readout.next_review_at ?? null,
    consentRecordIdentity,
    consent: expiryReached
      ? "recheck"
      : (consent?.status ?? (consent === null && packet ? "none" : "unknown")),
  } as const;
}
