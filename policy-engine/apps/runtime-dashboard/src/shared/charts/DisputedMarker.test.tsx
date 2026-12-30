import { render, screen } from "@testing-library/react";

import { DisputedMarker } from "@/shared/charts/DisputedMarker";

describe("DisputedMarker", () => {
  it("includes dispute attribution in the trigger label", () => {
    render(
      <DisputedMarker
        disputes={[
          {
            who: "Policy lab",
            why: "Bootstrap assumptions were challenged.",
            asOf: "2026-04-22",
          },
        ]}
      />,
    );

    expect(
      screen.getByRole("button", { name: /policy lab/i }),
    ).toBeInTheDocument();
  });

  it("labels a valid date or zoned instant as-of and omits malformed values", () => {
    render(
      <DisputedMarker
        disputes={[
          {
            who: "Date reviewer",
            why: "Date-scoped concern.",
            asOf: "2026-04-22",
          },
          {
            who: "Instant reviewer",
            why: "Instant-scoped concern.",
            asOf: "2026-04-22T15:10:00+05:30",
          },
          {
            who: "Epoch reviewer",
            why: "Epoch is valid.",
            asOf: "1970-01-01T00:00:00Z",
          },
          {
            who: "No-time reviewer",
            why: "No date supplied.",
            asOf: "2026-02-30",
          },
          {
            who: "Local-clock reviewer",
            why: "No zone supplied.",
            asOf: "2026-04-22T15:10:00",
          },
          { who: "Absent-time reviewer", why: "No date was supplied." },
        ]}
      />,
    );

    const trigger = screen.getByRole("button");
    expect(trigger).toHaveAccessibleName(/as of 2026-04-22/);
    expect(trigger).toHaveAccessibleName(/as of 2026-04-22T15:10:00\+05:30/);
    expect(trigger).toHaveAccessibleName(/as of 1970-01-01T00:00:00Z/);
    expect(trigger).not.toHaveAccessibleName(/as of 2026-02-30/);
    expect(trigger).not.toHaveAccessibleName(/Local-clock reviewer as of/);
    expect(trigger).not.toHaveAccessibleName(/Absent-time reviewer as of/);
    expect(trigger).toHaveAccessibleName(
      /No-time reviewer: No date supplied.*date unavailable/i,
    );
    expect(trigger).toHaveAccessibleName(
      /Absent-time reviewer: No date was supplied.*date unavailable/i,
    );
  });

  it("dispute marker carries owner fact without a local Glyph intent", () => {
    render(
      <DisputedMarker
        disputes={[
          {
            who: "Review board",
            why: "Owner-recorded disagreement remains open.",
            asOf: "2026-07-31",
          },
        ]}
      />,
    );

    const trigger = screen.getByRole("button", {
      name: /review board.*disagreement/i,
    });
    const factLabel = screen.getByText("Disputed", { selector: "span" });
    expect(trigger).toBeInTheDocument();
    expect(trigger.style.borderColor).not.toBe("");
    expect(trigger.style.color).toBe("");
    expect(factLabel.style.color).toBe(trigger.style.borderColor);
    const glyph = screen.getByRole("img", { name: "Disputed" });
    expect(glyph).not.toHaveAttribute("data-glyph-intent");
    expect(glyph.style.color).toBe("");
  });
});
