import { screen, within } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { ConnectorCharacterCards } from "./ConnectorCharacterCards";
import { buildConnectorCharacterCards } from "../domain/productionSlice";

const profiles = [
  {
    auth_policy: "none",
    base_url: "https://example.test/source",
    connector_available: true,
    connector_family: "source",
    description: "Source estimate",
    display_name: "Source profile",
    estimated_datasets: 25,
    profile_id: "source-profile",
    source_organization: "Registry",
  },
];

describe("ConnectorCharacterCards", () => {
  it("renders observed empty inventory and missing inventory distinctly without invented telemetry", () => {
    renderWithProviders(
      <ConnectorCharacterCards
        cards={buildConnectorCharacterCards({
          connectors: [
            {
              connector_id: "registered-empty",
              known_datasets: [],
              last_health_check: "2026-03-10T06:00:00Z",
              loaded: false,
              namespace: "source",
              version: "1.0.0",
            },
            {
              connector_id: "registered-unknown",
              loaded: true,
              namespace: "source",
              version: "1.0.0",
            },
          ],
          profiles,
        })}
      />,
    );

    const articles = screen.getAllByRole("article");
    expect(articles).toHaveLength(2);
    const observed = within(articles[0]);
    const unestablished = within(articles[1]);
    expect(observed.getByText("Datasets: 0")).toBeInTheDocument();
    expect(observed.getByText("unavailable")).toBeInTheDocument();
    expect(unestablished.getByText("Datasets: Unknown")).toBeInTheDocument();
    expect(unestablished.getByText("loaded")).toBeInTheDocument();
    expect(unestablished.queryByText("25")).not.toBeInTheDocument();

    for (const article of articles) {
      const card = within(article);
      const burn = card.getByTestId("quantity");
      expect(burn).toHaveTextContent("Unknown");
      expect(burn).toHaveAttribute("data-quantity-presentation", "unknown");
      expect(burn).toHaveAttribute("data-lineage-status", "untraced");
      expect(
        card.queryByText(/p50|p95|cost|last green|connector facts/i),
      ).toBeNull();
    }
  });

  it("leaves registry load status unknown on a profile-only card", () => {
    renderWithProviders(
      <ConnectorCharacterCards
        cards={buildConnectorCharacterCards({ profiles })}
      />,
    );

    const card = within(screen.getByRole("article"));
    expect(card.getByText("Datasets: Unknown")).toBeInTheDocument();
    expect(card.getByText("Profiles: 1")).toBeInTheDocument();
    expect(card.queryByText(/^loaded$|^unavailable$/)).toBeNull();
  });
});
