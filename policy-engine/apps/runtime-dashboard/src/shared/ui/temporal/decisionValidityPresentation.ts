import type { DecisionValidityStatus } from "@polisyos/runtime-api-client";

const decisionValidityStatusMembers = {
  active: true,
  requires_human_review: true,
  reissued: true,
  review_required: true,
  revoked: true,
  stale: true,
  superseded: true,
  warning: true,
  withdrawn: true,
} as const satisfies Record<DecisionValidityStatus, true>;

export type DecisionValidityRecognition =
  | "recognized"
  | "unrecognized"
  | "not_established";

export type DecisionValidityPresentation = Readonly<{
  label: string | null;
  recognition: DecisionValidityRecognition;
}>;

export function presentDecisionValidityStatus(
  status: string | null,
  translate: (path: string) => string,
): DecisionValidityPresentation {
  if (status === null) {
    return { label: null, recognition: "not_established" };
  }
  if (Object.hasOwn(decisionValidityStatusMembers, status)) {
    const recognizedStatus = status as DecisionValidityStatus;
    return {
      label: translate(
        "epochChrome.decisionValidityStatus." + recognizedStatus,
      ),
      recognition: "recognized",
    };
  }
  return {
    label:
      translate("epochChrome.unrecognizedDecisionValidityStatus") +
      ": " +
      status,
    recognition: "unrecognized",
  };
}
