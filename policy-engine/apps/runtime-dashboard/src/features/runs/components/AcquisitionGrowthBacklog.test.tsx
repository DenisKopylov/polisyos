import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { AcquisitionBacklogProjection } from "@polisyos/runtime-api-client";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";

import { AcquisitionGrowthBacklog } from "./AcquisitionGrowthBacklog";

function row(
  variableId: string,
  rank: number,
  routeDemand: number,
  rankingScore = 0,
): AcquisitionBacklogProjection {
  return {
    authority_boundary: "ranking_only_not_voi",
    binding_confidence: rankingScore / routeDemand,
    classification_basis: "not_established",
    gap_class: "not_established",
    rank,
    ranking_method: "interim_binding_confidence_x_route_demand",
    ranking_score: rankingScore,
    route_demand: routeDemand,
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
      backlog: [] as AcquisitionBacklogProjection[],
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
      ).toHaveTextContent(
        `Residual rows: ${backlog.length}; Ranking score: ${backlog.length}/${backlog.length}`,
      );
      const noGradient = screen.queryByText(
        /There is no nonzero priority gradient/iu,
      );
      expect(Boolean(noGradient)).toBe(showsNoGradient);
      expect(board).not.toHaveTextContent(/0 of 0 ranking scores/iu);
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
