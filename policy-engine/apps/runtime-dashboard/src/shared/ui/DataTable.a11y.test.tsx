import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { expectNoA11yViolations } from "@/test/a11y";

import { DataTable } from "./DataTable";

describe("DataTable accessibility", () => {
  it("lets keyboard users focus a named region containing a text-only table", async () => {
    const user = userEvent.setup();
    render(
      <>
        <button>Before results</button>
        <DataTable
          label="Policy results"
          rows={[{ id: "draft", outcome: "Limited" }]}
          rowKey={(row) => row.id}
          columns={[
            { key: "id", header: "Version", render: (row) => row.id },
            { key: "outcome", header: "Outcome", render: (row) => row.outcome },
          ]}
        />
        <button>After results</button>
      </>,
    );

    await user.tab();
    expect(
      screen.getByRole("button", { name: "Before results" }),
    ).toHaveFocus();
    await user.tab();
    const region = screen.getByRole("region", { name: "Policy results" });
    expect(region).toHaveFocus();
    expect(
      within(region).getByRole("columnheader", { name: "Outcome" }),
    ).toHaveAttribute("scope", "col");
    expect(within(region).getByRole("cell", { name: "Limited" })).toBeVisible();
    await user.tab();
    expect(screen.getByRole("button", { name: "After results" })).toHaveFocus();
  });

  it("has no detectable accessibility violations", async () => {
    await expectNoA11yViolations(
      <DataTable
        rows={[
          { id: "run-1", status: "completed" },
          { id: "run-2", status: "running" },
        ]}
        rowKey={(row) => row.id}
        columns={[
          {
            key: "id",
            header: "Run",
            render: (row) => row.id,
          },
          {
            key: "status",
            header: "Status",
            render: (row) => row.status,
          },
        ]}
      />,
    );
  });
});
