import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  EpochSemanticsProvider,
  useEpochSemantics,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { renderWithProviders } from "@/test/render";

const artifactBytes = readFileSync(
  resolve(process.cwd(), "public/atlas/trust-claim-posture.v1.json"),
);
const artifactValue = JSON.parse(artifactBytes.toString("utf8")) as {
  claims: Array<{
    claim_id: string;
    effective_state: string;
    subject: string | null;
    blocker_codes: string[];
    audiences: string[];
  }>;
  register_as_of: string;
};
const identityDocument = readFileSync(
  resolve(
    process.cwd(),
    "../../docs/system-design-decisions/policyos-identity-and-custody-boundary.md",
  ),
  "utf8",
);

function deriveRatifiedIdentity() {
  const statementSection = identityDocument.match(
    /## 1\. The decision in one sentence\s+(.+?)\s+## 2\./su,
  )?.[1];
  const statement = statementSection?.match(/\*\*(.+?)\*\*/su)?.[1];
  const paragraph = identityDocument.match(
    /\*\*Anti-roles \(binding\):\*\*\s*(.+?)(?:\n\n|$)/su,
  )?.[1];
  if (!statement || !paragraph) {
    throw new TypeError("ratified identity source is malformed");
  }
  const normalizedParagraph = paragraph.split(/\s+/u).join(" ");
  const roleSentence = `${normalizedParagraph.split(".", 1)[0]}.`;
  const antiRoles = [
    ...roleSentence.matchAll(/\bnot (?:an? )?(.+?)(?=, not |,? or not |\.)/gu),
  ].map((match) => match[1]!.trim().replace(/\.$/u, ""));
  return { antiRoles, statement };
}

const ratifiedIdentity = deriveRatifiedIdentity();
const enclosingCurrentEpoch = {
  asOf: "2026-12-01T00:00:00Z",
  asOfReason: null,
  currentEpochRef: `sha256:${"c".repeat(64)}`,
  epochRefs: [`sha256:${"c".repeat(64)}`],
  kind: "admitted",
  projectionSemanticHash: `sha256:${"d".repeat(64)}`,
  revalidationRequired: false,
  status: "current",
  validityStatus: "active",
} as const;

function EnclosingEpochStatusProbe() {
  return (
    <output data-testid="enclosing-epoch-status">
      {useEpochSemantics().status}
    </output>
  );
}

describe("TrustPosturePage", () => {
  afterEach(() => vi.restoreAllMocks());

  /* eslint-disable testing-library/no-node-access, testing-library/no-container -- Compare every ordered claim-bearing field and ratified anti-role across depth modes, including evidence structure. */
  it("defaults to PUBLIC and keeps claim-bearing values fixed across depth", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Promise.resolve(new Response(artifactBytes, { status: 200 })),
      ),
    );
    const { default: TrustPosturePage } = await import("./TrustPosturePage");
    const view = renderWithProviders(
      <EpochSemanticsProvider value={enclosingCurrentEpoch}>
        <EnclosingEpochStatusProbe />
        <TrustPosturePage />
      </EpochSemanticsProvider>,
      { initialEntries: ["/trust"] },
    );

    expect(await screen.findByTestId("trust-posture-page")).toBeInTheDocument();
    expect(screen.getByTestId("enclosing-epoch-status")).toHaveTextContent(
      "current",
    );
    await waitFor(() =>
      expect(
        view.container.querySelectorAll("[data-trust-claim-row]").length,
      ).toBeGreaterThan(0),
    );
    expect(screen.getByRole("button", { name: "Public view" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      screen.getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent(artifactValue.register_as_of);
    expect(
      screen.getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent("Register snapshot date");
    expect(screen.getByTestId("time-semantics-payload-as-of")).toHaveAttribute(
      "data-raw-value",
      artifactValue.register_as_of,
    );
    expect(screen.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      /not established/i,
    );
    expect(screen.getByTestId("time-semantics-revalidation")).toHaveTextContent(
      /not established/i,
    );

    const claimBearingBefore = [
      ...view.container.querySelectorAll("[data-trust-claim-bearing]"),
    ].map((node) => node.textContent);
    const selectedSystemIdentity = artifactValue.claims.find(
      (claim) => claim.subject === "system_identity",
    );
    expect(selectedSystemIdentity).toBeDefined();
    const systemIdentityRow = [
      ...view.container.querySelectorAll("[data-trust-claim-row]"),
    ].find(
      (row) =>
        row.querySelector("[data-trust-subject]")?.textContent ===
        selectedSystemIdentity!.subject,
    );
    expect(systemIdentityRow).toBeDefined();
    expect(
      systemIdentityRow?.querySelector("[data-trust-effective-state]"),
    ).toHaveTextContent(selectedSystemIdentity!.effective_state);
    expect(systemIdentityRow).toHaveTextContent("PolicyOS role and limits");
    expect(systemIdentityRow).toHaveTextContent("Claim ID");
    expect(systemIdentityRow).toHaveTextContent("Intended audiences");
    expect(systemIdentityRow).toHaveTextContent("Public");
    expect(systemIdentityRow).toHaveTextContent("Reviewer");
    expect(systemIdentityRow).toHaveTextContent("Technical details");
    expect(screen.getByTestId("trust-basis-currentness")).toHaveTextContent(
      /current version of the basis has not been established/i,
    );
    expect(screen.getByTestId("trust-basis-currentness")).toHaveTextContent(
      "epoch_projection_not_established",
    );
    const claimWithReason = artifactValue.claims.find(
      (claim) => claim.blocker_codes.length > 0,
    );
    expect(claimWithReason).toBeDefined();
    const reasonRow = view.container.querySelector(
      `[data-claim-id="${claimWithReason!.claim_id}"]`,
    );
    expect(reasonRow).toHaveTextContent("Reasons for this state");
    expect(reasonRow?.querySelector("[data-trust-blocker]")).toHaveTextContent(
      claimWithReason!.blocker_codes[0]!,
    );
    expect(
      view.container.querySelectorAll("[data-trust-evidence-detail]"),
    ).toHaveLength(0);
    const levels = screen.getByRole("group", { name: "View by audience" });
    expect(within(levels).getAllByRole("button")).toHaveLength(2);
    expect(within(levels).queryByRole("button", { name: "Expert" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reviewer view" }));
    expect(
      screen.getByRole("button", { name: "Reviewer view" }),
    ).toHaveAttribute("aria-pressed", "true");
    const claimBearingAfter = [
      ...view.container.querySelectorAll("[data-trust-claim-bearing]"),
    ].map((node) => node.textContent);
    expect(claimBearingAfter).toEqual(claimBearingBefore);
    expect(
      view.container.querySelectorAll("[data-trust-evidence-detail]").length,
    ).toBeGreaterThan(0);
    expect(
      view.container.querySelector("[data-trust-evidence-values]"),
    ).toBeVisible();
    expect(screen.getByTestId("trust-identity-statement").textContent).toBe(
      ratifiedIdentity.statement,
    );
    expect(
      screen.getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent(artifactValue.register_as_of);
    expect(
      screen.getByTestId("time-semantics-payload-as-of"),
    ).toHaveTextContent("Register snapshot date");
    expect(screen.getByTestId("time-semantics-payload-as-of")).toHaveAttribute(
      "data-raw-value",
      artifactValue.register_as_of,
    );
    expect(screen.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      /not established/i,
    );
    expect(
      [...view.container.querySelectorAll("[data-trust-anti-role]")].map(
        (node) => node.textContent,
      ),
    ).toEqual(ratifiedIdentity.antiRoles);
    expect(ratifiedIdentity.antiRoles).toHaveLength(7);
  });

  /* eslint-enable testing-library/no-node-access, testing-library/no-container */

  it.each([
    ["missing", 404, "not found"],
    ["corrupt", 200, "{}"],
  ] as const)(
    "fails visibly unavailable without temporal semantics for a %s artifact",
    async (_kind, status, body) => {
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => Promise.resolve(new Response(body, { status }))),
      );
      const { default: TrustPosturePage } = await import("./TrustPosturePage");
      renderWithProviders(<TrustPosturePage />, { initialEntries: ["/trust"] });

      expect(
        screen.queryByTestId("time-semantics-payload-as-of"),
      ).not.toBeInTheDocument();
      expect(
        await screen.findByTestId("trust-posture-unavailable"),
      ).toHaveTextContent(/unavailable/i);
      expect(
        screen.queryByTestId("time-semantics-payload-as-of"),
      ).not.toBeInTheDocument();
      expect(screen.queryByTestId("trust-posture-register")).toBeNull();
    },
  );
});
