import { screen, within } from "@testing-library/react";

import { distributionalHistogramPreviewSchema } from "@/api/validators";
import { buildArtifactHref } from "@/features/artifacts/domain/searchParams";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";

import DistributionalHistogramPreview from "./DistributionalHistogramPreview";

const sourceSnapshotRef = {
  artifact_id: `sha256:${"a".repeat(64)}`,
  kind: "foundry.state_snapshot",
  media_type: "application/json",
  manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
};

function measuredHistogram() {
  return distributionalHistogramPreviewSchema.parse({
    authority_scope: "descriptive_only",
    measurement_status: "measured",
    reason_code: "none",
    role: "baseline",
    slot_id: "agents.income",
    unit_id: "unit:usd",
    unit: {
      kind: "money",
      currency: "USD",
      nominal_year: 2024,
      price_base: "nominal",
    },
    source_snapshot_ref: sourceSnapshotRef,
    sample_size: 10,
    weighting_mode: "importance_weighted",
    bins: [
      { lower_edge: 80, upper_edge: 244, probability: 0.3 },
      { lower_edge: 244, upper_edge: 408, probability: 0.2 },
      { lower_edge: 408, upper_edge: 572, probability: 0 },
      { lower_edge: 572, upper_edge: 736, probability: 0.2 },
      { lower_edge: 736, upper_edge: 900, probability: 0.3 },
    ],
  });
}

describe("DistributionalHistogramPreview", () => {
  afterEach(() => window.localStorage.removeItem(LOCALE_STORAGE_KEY));

  it("renders only measured marginal bins and keeps zero probability visible", () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    renderWithProviders(
      <DistributionalHistogramPreview
        distributionalHistogram={measuredHistogram()}
      />,
    );

    expect(screen.getByTestId("distributional-histogram")).toHaveAttribute(
      "data-measurement-status",
      "measured",
    );
    expect(screen.getByText("Baseline")).toBeVisible();
    expect(screen.getByText("agents.income")).toBeVisible();
    expect(screen.getByText(/USD.*2024.*unit:usd/u)).toBeVisible();
    expect(screen.getByText("10")).toBeVisible();
    expect(
      within(screen.getByTestId("distributional-histogram")).getByTestId(
        "time-semantics-epoch",
      ),
    ).toHaveTextContent("Epoch not established");
    expect(screen.getByText("importance_weighted")).toBeVisible();
    const sourceLink = screen.getByRole("link", {
      name: `${sourceSnapshotRef.kind}: ${sourceSnapshotRef.artifact_id}`,
    });
    expect(sourceLink).toHaveAttribute(
      "href",
      buildArtifactHref(sourceSnapshotRef.artifact_id, {
        artifactRef: sourceSnapshotRef,
      }),
    );
    const zeroBin = within(screen.getByTestId("histogram-bins")).getByRole(
      "row",
      { name: "408–572 0%" },
    );
    expect(within(zeroBin).getByText("0%")).toBeVisible();
    expect(
      screen.getByText(/not a paired distribution of individual changes/u),
    ).toBeVisible();
    expect(screen.getByRole("img")).toBeInTheDocument();
  });

  it.each([
    {
      measurement_status: "not_measured",
      reason_code: "measurement_basis_absent",
      title: "Distribution not measured",
      reason: "measurement basis absent",
    },
    {
      measurement_status: "not_measured",
      reason_code: "distribution_attempt_not_selected",
      title: "Distribution not measured",
      reason: "a usable distribution analysis is not selected",
    },
    {
      measurement_status: "not_measured",
      reason_code: "source_size_limit",
      title: "Distribution not measured",
      reason: "source exceeds the supported size limit",
    },
    {
      measurement_status: "invalid_source",
      reason_code: "distribution_bins_invalid",
      title: "Distribution source is invalid",
      reason: "distribution bins invalid",
    },
  ] as const)(
    "keeps the typed $measurement_status reason visible without drawing bins",
    ({ measurement_status, reason_code, title, reason }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
      const distributionalHistogram =
        distributionalHistogramPreviewSchema.parse({
          authority_scope: "descriptive_only",
          measurement_status,
          reason_code,
          role: null,
          slot_id: null,
          unit_id: null,
          unit: null,
          source_snapshot_ref: null,
          sample_size: null,
          weighting_mode: null,
          bins: [],
        });

      renderWithProviders(
        <DistributionalHistogramPreview
          distributionalHistogram={distributionalHistogram}
        />,
      );

      expect(
        screen.getByTestId("distributional-histogram-status"),
      ).toHaveTextContent(title);
      expect(
        screen.getByTestId("distributional-histogram-status"),
      ).toHaveTextContent(reason);
      expect(
        within(
          screen.getByTestId("distributional-histogram-status"),
        ).getByTestId("time-semantics-epoch"),
      ).toHaveTextContent("Epoch not established");
      expect(screen.queryByRole("img")).not.toBeInTheDocument();
      expect(screen.queryByTestId("histogram-bins")).not.toBeInTheDocument();
    },
  );
});
