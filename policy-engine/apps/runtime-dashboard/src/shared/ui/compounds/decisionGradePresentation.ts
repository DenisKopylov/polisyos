import type { DecisionGrade } from "@polisyos/runtime-api-client";
import { isDecisionGrade } from "@/shared/lib/domain/decisionGrade";

export type DecisionGradePresentation =
  | Readonly<{
      classification: "recognized";
      ownerLabel: DecisionGrade;
      diagnosticValue: null;
    }>
  | Readonly<{
      classification: "unrecognized";
      ownerLabel: null;
      diagnosticValue: string | null;
    }>;

/**
 * Presents an owner-issued decision grade without inventing frontend authority.
 *
 * Values are recognized only when they exactly match the generated vocabulary.
 * Unknown strings remain available as diagnostics and never become labels.
 */
export function presentDecisionGradeLabel(
  ownerValue: unknown,
): DecisionGradePresentation {
  if (typeof ownerValue === "string" && isDecisionGrade(ownerValue)) {
    return Object.freeze({
      classification: "recognized" as const,
      ownerLabel: ownerValue,
      diagnosticValue: null,
    });
  }

  return Object.freeze({
    classification: "unrecognized" as const,
    ownerLabel: null,
    diagnosticValue: typeof ownerValue === "string" ? ownerValue : null,
  });
}
