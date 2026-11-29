import { screen } from "@testing-library/react";

import {
  ReviewPresenceSummary,
  type ReviewCollaborator,
} from "@/app/realtime/ReviewCollaborationIndicators";
import { renderWithProviders } from "@/test/render";

function participant(participantId: string): ReviewCollaborator {
  return {
    accentColor: "#aabbcc",
    displayName: `Reviewer ${participantId}`,
    isSelf: participantId === "self",
    lastSeenAt: "2026-11-29T20:00:00Z",
    participantId,
    sessionCount: 1,
  };
}

describe("ReviewPresenceSummary", () => {
  it("distinguishes unavailable count from observed zero, one, and two participants", () => {
    const view = renderWithProviders(
      <ReviewPresenceSummary
        connectionError={false}
        participants={null}
        status="waiting"
      />,
    );

    expect(
      screen.getByText("Connected, waiting for a participant snapshot"),
    ).toBeVisible();
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
    expect(screen.queryByText(/Solo review/u)).toBeNull();

    view.rerender(
      <ReviewPresenceSummary
        connectionError={false}
        participants={[]}
        status="live"
      />,
    );
    expect(screen.getByText("0 confirmed participants")).toBeVisible();

    view.rerender(
      <ReviewPresenceSummary
        connectionError={false}
        participants={[participant("self")]}
        status="live"
      />,
    );
    expect(screen.getByText("1 confirmed participant")).toBeVisible();
    expect(screen.getByText("You")).toBeVisible();

    view.rerender(
      <ReviewPresenceSummary
        connectionError={false}
        participants={[participant("self"), participant("other")]}
        status="live"
      />,
    );
    expect(screen.getByText("2 confirmed participants")).toBeVisible();
  });

  it("shows disconnected and connection failure as separate information", () => {
    renderWithProviders(
      <ReviewPresenceSummary
        connectionError
        participants={null}
        status="disconnected"
      />,
    );

    expect(screen.getByText("Review stream disconnected")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not connect to the review stream",
    );
    expect(screen.getByText("Participant count unavailable")).toBeVisible();
  });
});
