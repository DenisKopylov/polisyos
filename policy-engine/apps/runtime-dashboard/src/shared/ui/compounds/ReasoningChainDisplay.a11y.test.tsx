import { expectNoA11yViolations } from "@/test/a11y";
import { fireEvent, screen } from "@testing-library/react";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import type { ProductLocale } from "@/shared/i18n/locale";
import { renderWithProviders } from "@/test/render";
import { beforeEach } from "vitest";

import { ReasoningChainDisplay } from "./ReasoningChainDisplay";

const steps = [
  {
    detail: "The operator asked for a policy comparison.",
    id: "question",
    summary: "Compare two interventions.",
    title: "Policy question",
    type: "question" as const,
  },
  {
    detail: "The producer supplied a diagnostic result.",
    id: "conclusion",
    summary: "Intervention A dominates on the primary metric.",
    title: "Recommendation",
    type: "conclusion" as const,
  },
];

const disclosureCopy: Record<
  ProductLocale,
  { show: string; collapse: string; expandAll: string; collapseAll: string }
> = {
  en: {
    show: "Show details",
    collapse: "Collapse",
    expandAll: "Expand all",
    collapseAll: "Collapse all",
  },
  uk: {
    show: "Показати деталі",
    collapse: "Згорнути",
    expandAll: "Розгорнути все",
    collapseAll: "Згорнути все",
  },
};

describe("ReasoningChainDisplay accessibility", () => {
  beforeEach(() => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  });

  it("has no WCAG AA violations", async () => {
    await expectNoA11yViolations(<ReasoningChainDisplay steps={steps} />);

    const questionDetails = screen.getByRole("button", {
      name: "Show details",
      description: "Policy question",
    });
    const conclusionDetails = screen.getByRole("button", {
      name: "Show details",
      description: "Recommendation",
    });
    expect(questionDetails).toHaveAttribute("aria-expanded", "false");
    expect(questionDetails).toHaveAttribute("aria-controls");

    fireEvent.click(questionDetails);
    expect(questionDetails).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByRole("button", { name: "Expand all" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Expand all" }));
    expect(conclusionDetails).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByRole("button", { name: "Collapse all" }),
    ).toBeInTheDocument();
  });

  it.each(Object.entries(disclosureCopy))(
    "uses active %s copy and announces the next disclosure action through a mixed state",
    (locale, copy) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      renderWithProviders(<ReasoningChainDisplay steps={steps} />);

      const questionDetails = screen.getByRole("button", {
        name: copy.show,
        description: "Policy question",
      });
      const recommendationDetails = screen.getByRole("button", {
        name: copy.show,
        description: "Recommendation",
      });
      const expandAll = screen.getByRole("button", { name: copy.expandAll });

      expect(questionDetails).toHaveAttribute("aria-expanded", "false");
      expect(expandAll).toHaveAttribute("aria-expanded", "false");

      fireEvent.click(questionDetails);
      expect(questionDetails).toHaveAccessibleName(copy.collapse);
      expect(questionDetails).toHaveAccessibleDescription("Policy question");
      expect(expandAll).toHaveAccessibleName(copy.expandAll);
      expect(expandAll).toHaveAttribute("aria-expanded", "false");

      fireEvent.click(expandAll);
      expect(questionDetails).toHaveAttribute("aria-expanded", "true");
      expect(recommendationDetails).toHaveAttribute("aria-expanded", "true");
      const collapseAll = screen.getByRole("button", {
        name: copy.collapseAll,
      });
      expect(collapseAll).toHaveAttribute("aria-expanded", "true");

      fireEvent.click(questionDetails);
      expect(questionDetails).toHaveAccessibleName(copy.show);
      const expandAllFromMixedState = screen.getByRole("button", {
        name: copy.expandAll,
      });
      expect(expandAllFromMixedState).toHaveAttribute("aria-expanded", "false");

      fireEvent.click(expandAllFromMixedState);
      const finalCollapseAll = screen.getByRole("button", {
        name: copy.collapseAll,
      });
      fireEvent.click(finalCollapseAll);
      expect(questionDetails).toHaveAttribute("aria-expanded", "false");
      expect(recommendationDetails).toHaveAttribute("aria-expanded", "false");
      expect(
        screen.getByRole("button", { name: copy.expandAll }),
      ).toHaveAttribute("aria-expanded", "false");
    },
  );
});
