import type { ReactNode } from "react";
import { screen, within } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

vi.mock("motion/react", () => ({
  AnimatePresence: ({ children }: { children: ReactNode }) => children,
  MotionConfig: ({ children }: { children: ReactNode }) => children,
  motion: {
    div: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  },
}));

import { RunNarrativeView } from "../RunNarrativeView";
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

  it("shows all seven narrative headings without implying stage completion", () => {
    renderWithProviders(
      <RunNarrativeView
        narrative={{
          runId: "narrative-fixture",
          question: { question: "What should the review consider?" },
          data: { sources: [] },
          method: { methodology: "Illustrative method", rationale: "Draft" },
          findings: { estimate: 1, summary: "Candidate estimate" },
          robustness: { summary: "Diagnostic pending" },
          governance: {
            verdict: "review_required",
            passCount: 0,
            failCount: 0,
          },
          recommendation: { headline: "Review required" },
        }}
      />,
    );

    const chapters = screen.getAllByRole("region", { name: /^Chapter \d+:/u });
    expect(chapters.map((chapter) => chapter.id)).toEqual([
      "question",
      "data",
      "method",
      "findings",
      "robustness",
      "governance",
      "recommendation",
    ]);
    for (const chapter of chapters) {
      expect(
        within(chapter).getByRole("heading", { level: 2 }),
      ).toBeInTheDocument();
    }
    expect(screen.queryAllByLabelText(/^Status:/u)).toHaveLength(0);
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
