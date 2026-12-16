import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type {
  AcquisitionBacklogProjectionV2,
  LegacyDescriptiveAcquisitionBacklogProjection,
} from "@/features/runs/api/acquisitionRouteValidators";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";

import { AcquisitionGrowthBacklog } from "./AcquisitionGrowthBacklog";

function row(
  variableId: string,
  rank: number,
  routeDemand: number,
  rankingScore = 0,
): AcquisitionBacklogProjectionV2 {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_count: 1,
    binding_confidence: rankingScore / routeDemand,
    classification_basis: "not_established",
    gap_class: "not_established",
    gap_kind: "connector_gap",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: rankingScore,
    route_demand: routeDemand,
    score_status: "established",
    score_unavailable_reason: null,
    variable_id: variableId,
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
}

function unboundRow(
  variableId: string,
  rank: number,
): AcquisitionBacklogProjectionV2 {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_count: 0,
    binding_confidence: null,
    classification_basis: "not_established",
    gap_class: "not_established",
    gap_kind: "binding_gap",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: null,
    route_demand: 1,
    score_status: "not_established",
    score_unavailable_reason: "no_binding",
    variable_id: variableId,
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
}

function legacyDescriptiveRow(
  variableId: string,
  rank: number,
): LegacyDescriptiveAcquisitionBacklogProjection {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_confidence: null,
    classification_basis: "independently_reconciled",
    gap_class: "data_gap",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: null,
    route_demand: 3,
    score_status: "not_established",
    score_unavailable_reason: "legacy_v1_unmatched_batch_database",
    source_version: "legacy_v1_descriptive_only",
    variable_id: variableId,
    voi_owner_fit: "metric_residual_granularity_not_supported",
    voi_owner_integration: "routed_to_gy_n13b",
    voi_owner_ref:
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
  };
}

describe("AcquisitionGrowthBacklog", () => {
  it("discloses the zero-score basis and named VOI owner refusal", () => {
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[row("z.variable", 1, 1), row("a.variable", 2, 2)]}
        />
      </LocaleProvider>,
    );

    const board = screen.getByTestId("acquisition-growth-backlog");
    expect(board).toHaveTextContent(/2 of 2 ranking scores are 0\.0/iu);
    expect(
      screen.getByTestId("acquisition-backlog-score-coverage"),
    ).toHaveTextContent("2/2");
    expect(board).toHaveTextContent(/ranking only, not VOI/iu);
    expect(board).toHaveTextContent(
      "metric_residual_granularity_not_supported",
    );
    expect(board).toHaveTextContent(
      "polisyos.runtime.quality.acquisition_planner.plan_evidence_acquisition",
    );
  });

  it.each([
    {
      name: "empty backlog",
      backlog: [] as AcquisitionBacklogProjectionV2[],
      expectedSpread: "empty",
      showsNoGradient: false,
    },
    {
      name: "one reported score",
      backlog: [row("a.variable", 1, 1, 0.25)],
      expectedSpread: "single",
      showsNoGradient: true,
    },
    {
      name: "tied zero scores",
      backlog: [row("a.variable", 1, 1), row("b.variable", 2, 1)],
      expectedSpread: "tied",
      showsNoGradient: true,
    },
    {
      name: "tied nonzero scores",
      backlog: [row("a.variable", 1, 1, 0.25), row("b.variable", 2, 1, 0.25)],
      expectedSpread: "tied",
      showsNoGradient: true,
    },
    {
      name: "distinct scores",
      backlog: [
        row("higher.score", 2, 1, 0.75),
        row("lower.score", 1, 1, 0.25),
      ],
      expectedSpread: "varies",
      showsNoGradient: false,
    },
  ] as const)(
    "renders $name without changing server rank",
    ({ backlog, expectedSpread, showsNoGradient }) => {
      render(
        <LocaleProvider>
          <AcquisitionGrowthBacklog backlog={backlog} />
        </LocaleProvider>,
      );

      const board = screen.getByTestId("acquisition-growth-backlog");
      expect(board).toHaveAttribute(
        "data-ranking-score-spread",
        expectedSpread,
      );
      expect(board).toHaveTextContent(/ranking only, not VOI/iu);
      expect(
        screen.getByTestId("acquisition-backlog-score-count"),
      ).toHaveTextContent(`Residual rows: ${backlog.length}`);
      const noGradient = screen.queryByText(
        /No distinct score values among reported rows/iu,
      );
      expect(Boolean(noGradient)).toBe(showsNoGradient);
      expect(board).not.toHaveTextContent(/0 of 0 ranking scores/iu);
      expect(screen.queryAllByTestId("acquisition-backlog-empty")).toHaveLength(
        Number(backlog.length === 0),
      );
      const renderedRows = screen.queryAllByRole("listitem");
      expect(renderedRows).toHaveLength(backlog.length);
      expect(renderedRows.map((item) => item.dataset.variableId)).toEqual(
        [...backlog]
          .sort((left, right) => left.rank - right.rank)
          .map((item) => item.variable_id),
      );
    },
  );

  it("keeps a small nonzero score and distinct neighboring scores visible in server order", () => {
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[
            row("higher.score", 3, 1, 0.24),
            row("zero.score", 1, 2, 0),
            row("neighboring.score", 4, 1, 0.21),
            row("small.score", 2, 1, 0.04),
          ]}
        />
      </LocaleProvider>,
    );

    const board = screen.getByTestId("acquisition-growth-backlog");
    expect(board).toHaveAttribute("data-ranking-score-spread", "varies");
    expect(board).toHaveTextContent(/1 of 4 ranking scores is 0\.0/iu);
    const rankedRows = within(board).getAllByRole("listitem");
    expect(rankedRows.map((item) => item.dataset.variableId)).toEqual([
      "zero.score",
      "small.score",
      "higher.score",
      "neighboring.score",
    ]);
    expect(within(rankedRows[0]!).getByText("0.0")).toBeVisible();
    expect(within(rankedRows[1]!).getByText("0.04")).toBeVisible();
    expect(within(rankedRows[2]!).getByText("0.24")).toBeVisible();
    expect(within(rankedRows[3]!).getByText("0.21")).toBeVisible();
    expect(board).toHaveTextContent("ranking_only_not_voi");
  });

  it("separates an unavailable score from an established measured zero", () => {
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[row("measured.zero", 1, 1, 0), unboundRow("unbound", 2)]}
        />
      </LocaleProvider>,
    );

    expect(
      screen.getByTestId("acquisition-backlog-score-coverage"),
    ).toHaveTextContent("1/2; not established: 1");
    expect(screen.getByTestId("acquisition-growth-backlog")).toHaveTextContent(
      /1 of 1 ranking score is 0\.0/iu,
    );
    const renderedRows = screen.getAllByRole("listitem");
    expect(within(renderedRows[0]!).getByText("0.0")).toBeVisible();
    expect(within(renderedRows[0]!).getByText("established")).toBeVisible();
    expect(renderedRows[1]).toHaveTextContent("not established");
    expect(renderedRows[1]).toHaveTextContent(
      "No supported binding (no_binding)",
    );
    expect(within(renderedRows[1]!).queryByText("0.0")).not.toBeInTheDocument();
  });

  it("shows legacy provenance and never renders the old numeric v1 values", () => {
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[legacyDescriptiveRow("legacy.variable", 4)]}
          legacyFallbackReason="unmatched_batch_database"
        />
      </LocaleProvider>,
    );

    const board = screen.getByTestId("acquisition-growth-backlog");
    const row = screen.getByRole("listitem");
    expect(board).toHaveAttribute(
      "data-source-version",
      "legacy_v1_descriptive_only",
    );
    expect(
      screen.getByTestId("acquisition-backlog-legacy-source"),
    ).toHaveTextContent(
      /descriptive ranking from legacy v1.*Ranking scores and binding confidence are not established/iu,
    );
    expect(row).toHaveTextContent("legacy.variable");
    expect(row).toHaveTextContent("4");
    expect(row).toHaveTextContent(/legacy v1 score unavailable/iu);
    expect(row).not.toHaveTextContent("0.75");
    expect(row).not.toHaveTextContent("2.25");
    expect(row).not.toHaveTextContent("no_binding");
    expect(row).not.toHaveTextContent("Supported bindings");
    expect(row).not.toHaveTextContent("connector_gap");
    expect(row.getAttribute("data-acquisition-raw")).toContain(
      '"binding_confidence":null',
    );
    expect(row.getAttribute("data-acquisition-raw")).toContain(
      '"ranking_score":null',
    );
  });

  it("keeps the legacy limitation visible for an empty ranked set", () => {
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[]}
          legacyFallbackReason="unmatched_batch_database"
        />
      </LocaleProvider>,
    );

    expect(
      screen.getByTestId("acquisition-backlog-legacy-source"),
    ).toBeVisible();
    expect(screen.getByTestId("acquisition-backlog-empty")).toBeVisible();
  });

  it("counts positive equal-score groups without reordering server ranks", () => {
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[row("tie.second", 2, 1, 0.5), row("tie.first", 1, 1, 0.5)]}
        />
      </LocaleProvider>,
    );

    expect(
      screen.getByTestId("acquisition-backlog-tied-score-groups"),
    ).toHaveTextContent("There is 1 equal-score group among reported rows.");
    const renderedRows = screen.getAllByRole("listitem");
    expect(renderedRows.map((item) => item.dataset.variableId)).toEqual([
      "tie.first",
      "tie.second",
    ]);
    expect(within(renderedRows[0]!).getByText("0.5")).toBeVisible();
  });

  it("labels local ordering without changing source ordinals", async () => {
    const user = userEvent.setup();
    render(
      <LocaleProvider>
        <AcquisitionGrowthBacklog
          backlog={[row("z.variable", 1, 1), row("a.variable", 2, 2)]}
        />
      </LocaleProvider>,
    );

    await user.selectOptions(
      screen.getByLabelText(/view order/iu),
      "variable_id",
    );
    expect(screen.getByText("local_order_override")).toBeInTheDocument();
    const renderedRows = screen.getAllByRole("listitem");
    expect(renderedRows.map((item) => item.dataset.variableId)).toEqual([
      "a.variable",
      "z.variable",
    ]);
    expect(within(renderedRows[0]!).getByText("2")).toBeInTheDocument();
  });
});
