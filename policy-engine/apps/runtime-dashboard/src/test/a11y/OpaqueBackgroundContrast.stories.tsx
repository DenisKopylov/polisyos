import type { CSSProperties, PropsWithChildren } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import type {
  DecisionPacketAuthoredBlock,
  DepthNDomainRunProjection,
  PolicyDesignCaseProjectionBlocker,
  ProjectionFreshness,
} from "@polisyos/runtime-api-client";
import { Badge } from "@polisyos/atlas-ui";
import axe from "axe-core";
import { expect, within } from "storybook/test";

import { CandidateFrame } from "@/shared/ui/compounds/CandidateFrame";
import { NegativeCertificateCard } from "@/shared/ui/compounds/NegativeCertificateCard";
import { WeakestLinkExplainer } from "@/shared/ui/compounds/WeakestLinkExplainer";
import { ProvenanceMiniGraph } from "@/shared/ui/quantity/ProvenanceMiniGraph";
import { ProvenancePopover } from "@/shared/ui/quantity/ProvenancePopover";
import type {
  LineageGraphView,
  QuantityValue,
} from "@/shared/ui/quantity/quantity.types";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";
import { depthNDomainRunFixture } from "@/test/fixtures/depthNCycleBoard";

import {
  classifyOpaqueBackgroundContrast,
  hasOpaqueBackground,
  OPAQUE_BACKGROUND_CONTRAST_SOURCES,
  type AxeContrastPass,
  type OpaqueBackgroundContrastObservation,
  type OpaqueBackgroundContrastSourceId,
} from "./opaqueBackgroundContrast";

const OPAQUE_BACKGROUND_STYLE = {
  backgroundColor: "rgb(255, 255, 255)",
  backgroundImage: "none",
  transition: "none",
} satisfies CSSProperties;

const TEXT_CONTRAST_OPTIONS = {
  elementRef: true,
  resultTypes: ["passes", "violations", "incomplete"],
  runOnly: { type: "rule", values: ["color-contrast"] },
} satisfies axe.RunOptions;

const candidateBlock = {
  author: "drafter",
  author_agent_version: "fixture-only",
  confidence: 0.61,
  content:
    "Candidate material remains non-authoritative while this fixture measures its rendered contrast.",
  reviewed_by_human: false,
  sources: [],
  timestamp: "2026-08-11T12:00:00.000Z",
} satisfies DecisionPacketAuthoredBlock;

const blocker = {
  code: "fixture_missing_grounded_effect",
  evidence_ref: "fixture://evidence/missing-grounded-effect",
  message:
    "No producer-signed grounded effect is available in this browser fixture.",
  module_id: "ds6-browser-fixture",
  next_action: "Load producer-signed evidence before promotion.",
  owner: "fixture-only",
  severity: "blocking",
} satisfies PolicyDesignCaseProjectionBlocker;

const weakestLinkUnavailable = depthNDomainRunFixture({
  design_problem_ref: "fixture://design-problem/ds6-contrast",
  domain_role: "fixture_only",
  evidence_class: "fixture_only",
  evidence_witness: { availability: "artifact_missing" },
  generation_cycle_run_id: "fixture://generation-cycle/ds6-contrast",
  terminal_distribution: { fixture_only: 1 },
  weakest_links: [],
} satisfies Partial<DepthNDomainRunProjection>);

const freshness = {
  basis: "source_timestamp",
  observed_at: "2026-08-11T12:00:00.000Z",
  source_as_of: null,
  state: "artifact_missing",
} satisfies ProjectionFreshness;

const untracedQuantity = {
  label: "Fixture-only effect estimate",
  lineage: {
    freshness: "unknown",
    id: "untraced",
    reason_code: "fixture_only_ds6_contrast",
    status: "untraced",
  },
  metric_id: "fixture_only_effect_estimate",
  point: null,
  quantity_class: "decision",
  time: {
    tx_at: "2026-08-11T12:00:00.000Z",
    valid_at: "2026-08-11T11:58:00.000Z",
  },
  unit: { code: "1", display: "ratio", system: "ucum" },
} satisfies QuantityValue;

const populatedLineage = {
  compact_summary: [
    { id: "source", kind: "source", label: "Source record" },
    { id: "transform", kind: "transform", label: "Normalized input" },
    { id: "model", kind: "model", label: "Effect model" },
    { id: "result", kind: "result", label: "Effect estimate" },
  ],
  edges: [],
  exports: { openlineage: "", prov: "" },
  freshness: "current",
  id: "fixture://lineage/ds6-contrast",
  nodes: [],
  status: "verified",
} satisfies LineageGraphView;

function OpaqueSource({
  children,
  sourceId,
}: PropsWithChildren<{
  sourceId: Exclude<OpaqueBackgroundContrastSourceId, "provenance-popover">;
}>) {
  return (
    <section
      className="border-line text-foreground rounded-xl border p-4"
      data-opaque-contrast-source={sourceId}
      style={OPAQUE_BACKGROUND_STYLE}
    >
      {children}
    </section>
  );
}

function RenderedContrastFixture() {
  return (
    <div
      className="grid gap-4 lg:grid-cols-2"
      data-opaque-contrast-fixture="true"
      style={OPAQUE_BACKGROUND_STYLE}
    >
      <OpaqueSource sourceId="badge-neutral">
        <Badge kind="neutral">Neutral evidence state</Badge>
      </OpaqueSource>

      <div
        className="border-line rounded-xl border p-4"
        style={OPAQUE_BACKGROUND_STYLE}
      >
        <ProvenancePopover
          className="bg-white"
          onOpenChange={() => undefined}
          open
          quantity={untracedQuantity}
        >
          <button className="underline" type="button">
            Fixture provenance details
          </button>
        </ProvenancePopover>
      </div>

      <OpaqueSource sourceId="provenance-mini-graph">
        <ProvenanceMiniGraph lineage={populatedLineage} />
      </OpaqueSource>

      <OpaqueSource sourceId="time-semantics-label">
        <TimeSemanticsLabel
          cacheAgeLabel="fixture_only"
          freshness={freshness}
          payloadAsOf="2026-08-11T12:00:00.000Z"
          txAt="2026-08-11T12:00:00.000Z"
          validAt="2026-08-11T11:58:00.000Z"
        />
      </OpaqueSource>

      <OpaqueSource sourceId="candidate-frame">
        <CandidateFrame
          block={candidateBlock}
          mayNotUseFor={["approval", "publication"]}
          title="Candidate recommendation"
        />
      </OpaqueSource>

      <OpaqueSource sourceId="negative-certificate-card">
        <NegativeCertificateCard blocker={blocker} />
      </OpaqueSource>

      <OpaqueSource sourceId="weakest-link-explainer">
        <WeakestLinkExplainer projection={weakestLinkUnavailable} />
      </OpaqueSource>
    </div>
  );
}

const meta = {
  title: "DS6/A11y/Opaque Background Contrast",
  parameters: {
    a11y: { test: "error" },
    docs: {
      description: {
        component:
          "Test-only real-browser fixture for the seven DS4 contrast-incomplete source identities.",
      },
    },
  },
  render: () => <RenderedContrastFixture />,
} satisfies Meta;

export default meta;

type Story = StoryObj<typeof meta>;

export const SevenDeclaredSources: Story = {
  play: async ({ canvasElement }) => {
    const document = canvasElement.ownerDocument;
    const controlledHarness = establishOpaqueHarness(document, canvasElement);
    const fixture = document.querySelector<HTMLElement>(
      '[data-opaque-contrast-fixture="true"]',
    );
    if (!fixture) {
      throw new Error("The opaque contrast fixture surface is missing.");
    }
    controlledHarness.push(fixture);
    for (const element of controlledHarness) {
      await expect(hasOpaqueBackground(element)).toBe(true);
    }

    const popover = await within(document.body).findByLabelText("Provenance");
    popover.setAttribute("data-opaque-contrast-source", "provenance-popover");

    const candidateFrame = document.querySelector<HTMLElement>(
      '[data-opaque-contrast-source="candidate-frame"]',
    );
    if (!candidateFrame) {
      throw new Error("The CandidateFrame contrast source is missing.");
    }
    const candidateGlyph = requireCandidateNonTextGlyph(candidateFrame);
    const candidateStatus = requireCandidateAccessibleStatus(candidateFrame);
    await expect(candidateStatus).toHaveAccessibleName(
      "Unknown decision grade. From the decision grade field",
    );
    const authorAnnouncement =
      requireCandidateAuthorAnnouncement(candidateFrame);
    await expect(authorAnnouncement).toHaveTextContent(
      "AI-generated by Drafter.",
    );
    await expectUndeclaredAriaHiddenContentFailsClosed(
      candidateFrame,
      candidateGlyph,
    );

    const observations: OpaqueBackgroundContrastObservation[] = [];
    const incompleteDiagnostics: string[] = [];
    for (const source of OPAQUE_BACKGROUND_CONTRAST_SOURCES) {
      const matches = Array.from(document.querySelectorAll(source.selector));
      await expect(matches).toHaveLength(1);
      const element = matches[0];
      if (!(element instanceof HTMLElement)) {
        throw new TypeError(
          `${source.sourceId} did not resolve to an HTMLElement.`,
        );
      }

      const opaqueBackdrop = hasOpaqueBackground(element);
      await expect(opaqueBackdrop).toBe(true);

      const results = await runTextContrast(
        element,
        source.sourceId === "candidate-frame" ? candidateGlyph : undefined,
      );
      incompleteDiagnostics.push(
        ...results.incomplete.flatMap((result) =>
          result.nodes.flatMap((node) =>
            [...node.any, ...node.all, ...node.none].map(
              (check) => `${result.id}: ${check.message}`,
            ),
          ),
        ),
      );
      observations.push({
        sourceId: source.sourceId,
        opaqueBackdrop,
        violationCount: countNodes(results.violations),
        incompleteCount: countNodes(results.incomplete),
        contrastPasses: extractNumericPasses(results),
      });
    }

    const classification = classifyOpaqueBackgroundContrast(observations);
    if (classification.failures.length > 0) {
      throw new Error(
        `Opaque contrast classification failed: ${JSON.stringify(classification.failures)}; axe diagnostics (unattributed): ${JSON.stringify(incompleteDiagnostics)}`,
      );
    }
    await expect(classification.status).toBe("pass");
    await expect(classification.passed).toBe(7);
    await expect(classification.receipts).toHaveLength(7);
  },
};

function requireCandidateNonTextGlyph(
  candidateFrame: HTMLElement,
): HTMLElement {
  const glyphs = Array.from(
    candidateFrame.querySelectorAll<HTMLElement>(
      '[data-a11y-contrast-decoration="authorship-glyph"]',
    ),
  );
  if (glyphs.length !== 1) {
    throw new Error(
      `Expected exactly one contracted CandidateFrame non-text authorship glyph; received ${glyphs.length}.`,
    );
  }
  const glyph = glyphs[0];
  const content = glyph?.textContent?.trim();
  if (
    !glyph ||
    glyph.getAttribute("aria-hidden") !== "true" ||
    glyph.tagName !== "SPAN" ||
    content !== "⊙" ||
    /[\p{L}\p{N}]/u.test(content)
  ) {
    throw new Error(
      "The bounded CandidateFrame non-text decoration changed identity.",
    );
  }
  return glyph;
}

function requireCandidateAccessibleStatus(
  candidateFrame: HTMLElement,
): HTMLElement {
  const groups = Array.from(
    candidateFrame.querySelectorAll<HTMLElement>('[role="group"][aria-label]'),
  ).filter((element) => hasMatchingAccessibleText(element));
  if (groups.length !== 1) {
    throw new Error(
      `Expected exactly one named CandidateFrame status group; received ${groups.length}.`,
    );
  }
  return groups[0];
}

function requireCandidateAuthorAnnouncement(
  candidateFrame: HTMLElement,
): HTMLElement {
  const announcements = Array.from(
    candidateFrame.querySelectorAll<HTMLElement>(".sr-only"),
  ).filter((element) =>
    normalizeText(element.textContent).startsWith("AI-generated by Drafter."),
  );
  if (announcements.length !== 1) {
    throw new Error(
      `Expected one accessible Drafter announcement for the decorative glyph; received ${announcements.length}.`,
    );
  }
  return announcements[0];
}

async function expectUndeclaredAriaHiddenContentFailsClosed(
  candidateFrame: HTMLElement,
  excludedGlyph: HTMLElement,
): Promise<void> {
  const witness = candidateFrame.ownerDocument.createElement("span");
  witness.setAttribute("aria-hidden", "true");
  witness.textContent = "Undeclared visible text witness";
  candidateFrame.append(witness);
  try {
    await expect(() => runTextContrast(candidateFrame, excludedGlyph)).toThrow(
      "Undeclared text-bearing aria-hidden content",
    );
  } finally {
    witness.remove();
  }

  candidateFrame.setAttribute("aria-hidden", "true");
  try {
    await expect(() => runTextContrast(candidateFrame, excludedGlyph)).toThrow(
      "Undeclared text-bearing aria-hidden content",
    );
  } finally {
    candidateFrame.removeAttribute("aria-hidden");
  }
}

function assertNoUndeclaredAriaHiddenContent(
  source: HTMLElement,
  excludedGlyph?: HTMLElement,
): HTMLElement[] {
  const candidates = [
    ...(source.matches('[aria-hidden="true"]') ? [source] : []),
    ...source.querySelectorAll<HTMLElement>('[aria-hidden="true"]'),
  ];
  const textBearingAriaHidden = candidates.filter((element) =>
    element.textContent?.trim(),
  );
  const undeclared = textBearingAriaHidden.filter(
    (element) =>
      element !== excludedGlyph &&
      !hasMatchingAccessibleText(
        element.closest<HTMLElement>('[role="group"][aria-label]'),
      ),
  );
  if (undeclared.length > 0) {
    throw new Error(
      `Undeclared text-bearing aria-hidden content entered the text-contrast scope (${undeclared.length} node(s)).`,
    );
  }
  return textBearingAriaHidden.filter((element) => element !== excludedGlyph);
}

function normalizeText(value: string | null): string {
  return value?.replace(/\s+/gu, " ").trim() ?? "";
}

function hasMatchingAccessibleText(element: HTMLElement | null): boolean {
  if (!element) return false;
  const accessibleName = normalizeText(element.getAttribute("aria-label"));
  const visibleText = normalizeText(element.textContent);
  return accessibleName.length > 0 && accessibleName === visibleText;
}

function runTextContrast(
  element: HTMLElement,
  excludedGlyph?: HTMLElement,
): Promise<axe.AxeResults> {
  if (excludedGlyph && !element.contains(excludedGlyph)) {
    throw new Error(
      "The bounded non-text exclusion is outside its declared source.",
    );
  }
  const accessibleTextProxies = assertNoUndeclaredAriaHiddenContent(
    element,
    excludedGlyph,
  );
  const hiddenStates = accessibleTextProxies.map((node) => ({
    node,
    value: node.getAttribute("aria-hidden"),
  }));
  // Keep the accessible group name check separate from visible contrast: axe
  // should measure the text that is visually rendered behind that name.
  for (const { node } of hiddenStates) {
    node.removeAttribute("aria-hidden");
  }
  const restoreHiddenState = () => {
    for (const { node, value } of hiddenStates) {
      if (value === null) {
        node.removeAttribute("aria-hidden");
      } else {
        node.setAttribute("aria-hidden", value);
      }
    }
  };
  try {
    const results = excludedGlyph
      ? axe.run(
          { exclude: excludedGlyph, include: element },
          TEXT_CONTRAST_OPTIONS,
        )
      : axe.run(element, TEXT_CONTRAST_OPTIONS);
    return results.finally(restoreHiddenState);
  } catch (error) {
    restoreHiddenState();
    throw error;
  }
}

function establishOpaqueHarness(
  document: Document,
  canvasElement: HTMLElement,
): HTMLElement[] {
  const controlledAncestors: HTMLElement[] = [
    document.documentElement,
    document.body,
  ];
  let current: HTMLElement | null = canvasElement;
  while (current && current !== document.body) {
    controlledAncestors.push(current);
    current = current.parentElement;
  }
  for (const element of controlledAncestors) {
    Object.assign(element.style, OPAQUE_BACKGROUND_STYLE);
  }
  return controlledAncestors;
}

function countNodes(results: axe.Result[]): number {
  return results.reduce((total, result) => total + result.nodes.length, 0);
}

function extractNumericPasses(results: axe.AxeResults): AxeContrastPass[] {
  return results.passes.flatMap((result) =>
    result.nodes.flatMap((node) =>
      [...node.any, ...node.all, ...node.none].flatMap((check) => {
        const data = check.data as Record<string, unknown> | null;
        if (!data || !("contrastRatio" in data)) {
          return [];
        }
        return [
          {
            contrastRatio: parseAxeRatio(data.contrastRatio),
            expectedContrastRatio: parseAxeRatio(data.expectedContrastRatio),
          },
        ];
      }),
    ),
  );
}

function parseAxeRatio(value: unknown): unknown {
  if (typeof value === "number") {
    return value;
  }
  if (typeof value !== "string") {
    return value;
  }
  const match = /^(\d+(?:\.\d+)?):1$/.exec(value);
  return match ? Number(match[1]) : value;
}
