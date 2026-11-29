import type { ReactNode } from "react";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

vi.mock("motion/react", () => ({
  AnimatePresence: ({ children }: { children: ReactNode }) => children,
  MotionConfig: ({ children }: { children: ReactNode }) => children,
  motion: {
    div: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  },
}));

import { NarrativeChapter, type ChapterStatus } from "./NarrativeChapter";

describe("NarrativeChapter", () => {
  it("keeps an accessible heading without inventing progress when status is absent", () => {
    renderWithProviders(
      <NarrativeChapter id="results" number={4} title="Results">
        Report body
      </NarrativeChapter>,
    );

    expect(
      screen.getByRole("heading", { level: 2, name: "Results" }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Status:/u)).not.toBeInTheDocument();
  });

  it.each<[ChapterStatus, string]>([
    ["pending", "\u25cb"],
    ["active", "\u25d4"],
    ["completed", "\u2713"],
  ])("shows the declared %s status", (status, icon) => {
    renderWithProviders(
      <NarrativeChapter id="results" number={4} title="Results" status={status}>
        Report body
      </NarrativeChapter>,
    );

    expect(screen.getByLabelText(`Status: ${status}`)).toHaveTextContent(icon);
  });
});
