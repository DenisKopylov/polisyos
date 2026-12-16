import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import {
  createCausalDraftIdentificationDisplay,
  type CausalEdgeData,
} from "../types";
import { EdgeDetailPanel } from "./EdgeDetailPanel";

describe("EdgeDetailPanel", () => {
  it("draws only the reported edge interval and level", () => {
    const edge: CausalEdgeData = {
      ci: { lower: -0.4, upper: 0.8, level: 0.8 },
      estimate: 0.2,
      id: "treatment-outcome",
      source: "treatment",
      status: createCausalDraftIdentificationDisplay("identified"),
      target: "outcome",
    };

    renderWithProviders(<EdgeDetailPanel edge={edge} onClose={vi.fn()} />);

    expect(screen.getByRole("img", { name: /80%/ })).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: /95%|50%/ }),
    ).not.toBeInTheDocument();
  });
});
