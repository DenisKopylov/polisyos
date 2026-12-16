import { useEffect, useState } from "react";

import { asRecord } from "@/shared/lib/parsing";

/** Refuse inconsistent live assessments before either the card or raw preview renders. */
function readDecisionGradeAssessment(
  payload: unknown,
): Record<string, unknown> | null {
  const card = asRecord(payload);
  const issues = asRecord(card?.issues);
  const warnings = card?.decision_warnings;
  const count = issues?.warning_count;
  const blockers = issues?.blocker_count;
  if (
    !card ||
    card.decision_authority_scope !== "internal_export_assessment_only" ||
    card.decision_can_authorize_action !== false ||
    ![
      card.source_hash,
      card.run_id,
      card.decision_status,
      card.decision_status_source,
      card.decision_version_source,
      card.decision_audience,
      card.decision_freshness,
      card.decision_next_step,
    ].every((value) => typeof value === "string" && value.trim()) ||
    !Array.isArray(warnings) ||
    warnings.some((value) => typeof value !== "string" || !value.trim()) ||
    typeof count !== "number" ||
    !Number.isSafeInteger(count) ||
    count < 0 ||
    typeof blockers !== "number" ||
    !Number.isSafeInteger(blockers) ||
    blockers < 0
  ) {
    return null;
  }

  // The owner summarizes warning presence, not the number of reason strings.
  // Terminal states can have a blocking reason even with zero warning count.
  if (card.verdict === "APPROVE") {
    return card.decision_status === "valid" &&
      card.decision_freshness === "current" &&
      card.decision_suitability === "admissible" &&
      typeof card.decision_version === "string" &&
      /^generation=\d+ sha256:[0-9a-f]{64}$/u.test(card.decision_version) &&
      ["public", "reviewer", "expert", "machine"].includes(
        String(card.decision_audience),
      ) &&
      !blockers &&
      !count &&
      !warnings.length
      ? card
      : null;
  }
  if (
    card.verdict !== "REVIEW" ||
    (card.decision_suitability !== "blocked" &&
      card.decision_suitability !== "limited" &&
      card.decision_suitability !== "unknown")
  ) {
    return null;
  }
  if (
    warnings.length === 0 &&
    (count > 0 || blockers === 0 || card.decision_suitability !== "blocked")
  ) {
    return null;
  }
  return card;
}

/** Match the ordered, versioned UTF-8 fields emitted by DecisionCard.to_dict. */
function assessmentBytes(card: Record<string, unknown>): string {
  const issues = asRecord(card.issues);
  return JSON.stringify([
    "decision-assessment@1",
    card.source_hash,
    card.run_id,
    card.decision_audience,
    card.decision_authority_scope,
    card.decision_can_authorize_action,
    card.decision_status,
    card.decision_status_source,
    card.decision_version,
    card.decision_version_source,
    card.decision_freshness,
    card.decision_suitability,
    card.decision_next_step,
    card.decision_warnings,
    issues?.blocker_count,
    issues?.warning_count,
    card.verdict,
    card.confidence,
    card.policy_summary,
  ]);
}

/** Hold both the typed rendering and raw preview until this exact assessment matches. */
export function useDecisionGradeAssessment(
  payload: unknown,
): Record<string, unknown> | null | undefined {
  const card = readDecisionGradeAssessment(payload);
  const expected = card?.decision_assessment_sha256;
  const body =
    card &&
    typeof expected === "string" &&
    /^sha256:[a-f0-9]{64}$/u.test(expected)
      ? assessmentBytes(card)
      : null;
  const [checked, setChecked] = useState<{
    body: string;
    digest: string | null;
  } | null>(null);
  useEffect(() => {
    if (body === null) return;
    let active = true;
    async function check(content: string) {
      let digest: string | null = null;
      try {
        const bytes = await globalThis.crypto.subtle.digest(
          "SHA-256",
          new TextEncoder().encode(content),
        );
        digest =
          "sha256:" +
          Array.from(new Uint8Array(bytes), (b) =>
            b.toString(16).padStart(2, "0"),
          ).join("");
      } catch {
        // Secure-context hashing is unavailable. The assessment stays hidden.
      }
      if (active) setChecked({ body: content, digest });
    }
    void check(body);
    return () => {
      active = false;
    };
  }, [body]);
  if (body === null) return null;
  if (checked?.body !== body) return undefined;
  return checked.digest === expected ? card : null;
}
