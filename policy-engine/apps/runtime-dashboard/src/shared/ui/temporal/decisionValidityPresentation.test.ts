import { describe, expect, it } from "vitest";

import { presentDecisionValidityStatus } from "./decisionValidityPresentation";

describe("DecisionValidity presentation", () => {
  it("recognizes the generated status domain without prototype inheritance", () => {
    const translate = (path: string) =>
      path === "epochChrome.decisionValidityStatus.review_required"
        ? "Review required"
        : "Unrecognized DecisionValidity status";

    expect(presentDecisionValidityStatus("review_required", translate)).toEqual(
      {
        label: "Review required",
        recognition: "recognized",
      },
    );
    for (const rawStatus of [
      "approved",
      "constructor",
      "toString",
      "__proto__",
    ]) {
      expect(presentDecisionValidityStatus(rawStatus, translate)).toEqual({
        label: "Unrecognized DecisionValidity status: " + rawStatus,
        recognition: "unrecognized",
      });
    }
  });

  it("keeps absence distinct from an unrecognized owner value", () => {
    expect(presentDecisionValidityStatus(null, (path) => path)).toEqual({
      label: null,
      recognition: "not_established",
    });
  });
});
