import { readFileSync } from "node:fs";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { expect, it, vi } from "vitest";

import type { components } from "@/api/types";
import { useAuthz } from "@/app/authz/AuthzProvider";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { ClerkContextCandidate } from "./ClerkContextCandidate";

vi.mock("@/shared/lib/constants", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/lib/constants")>()),
  API_BASE_URL: "http://localhost",
}));

const requestPath =
  "http://localhost/api/v1/evidence/context-candidates/training-case";
const ref = {
  artifact_id: "sha256:" + "1".repeat(64),
  manifest_profile_sha256: "sha256:" + "2".repeat(64),
  kind: "runtime.model_context.candidate",
  media_type: "application/json",
};
const blocked = {
  status: "blocked",
  reason: "model_context_scope_mismatch",
  explanation: "Payload outside the configured scope",
  citations: [],
  omissions: [],
  authoritative_for: [],
} satisfies components["schemas"]["ContextCandidateReading"];

function renderAuthorizedCandidate(entry: string) {
  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json(TEST_AUTH_ME_RESPONSE),
    ),
  );

  function IdentityBoundCandidate() {
    const authz = useAuthz();
    return authz.status === "ready" ? <ClerkContextCandidate /> : null;
  }

  renderWithProviders(<IdentityBoundCandidate />, { initialEntries: [entry] });
}

it("opens the exact selected profile from the producer and withholds blocked prose", async () => {
  const requests: URL[] = [];
  server.use(
    http.post(requestPath, () => HttpResponse.json(ref)),
    http.get(requestPath, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json(blocked);
    }),
  );
  renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
  await userEvent.click(
    await screen.findByRole("button", { name: "Run selected model" }),
  );
  expect(await screen.findByText("Candidate blocked")).toBeVisible();
  expect(screen.getByText("model_context_scope_mismatch")).toBeVisible();
  expect(screen.queryByText(blocked.explanation)).not.toBeInTheDocument();
  expect(requests).toHaveLength(1);
  expect(requests[0]?.searchParams.get("artifact_id")).toBe(ref.artifact_id);
  expect(requests[0]?.searchParams.get("manifest_profile_sha256")).toBe(
    ref.manifest_profile_sha256,
  );
});

const liveWitness = process.env.POLISYOS_L04_CONTEXT_WITNESS;
it.skipIf(!liveWitness)(
  "renders the same native candidate, exact editions and calculation",
  async () => {
    const sealed = JSON.parse(readFileSync(liveWitness!, "utf8")) as {
      ref: typeof ref;
      candidate: components["schemas"]["ContextCandidateReading"];
    };
    server.use(
      http.get(requestPath, ({ request }) => {
        const query = new URL(request.url).searchParams;
        expect(query.get("artifact_id")).toBe(sealed.ref.artifact_id);
        expect(query.get("manifest_profile_sha256")).toBe(
          sealed.ref.manifest_profile_sha256,
        );
        return HttpResponse.json(sealed.candidate);
      }),
    );
    const query = new URLSearchParams({
      candidateCase: "training-case",
      candidate: sealed.ref.artifact_id,
      candidateProfile: sealed.ref.manifest_profile_sha256,
    });
    renderAuthorizedCandidate(`/?${query}`);
    expect(await screen.findByText("Unverified model candidate")).toBeVisible();
    const calculation = sealed.candidate.independent_calculation;
    if (!calculation)
      throw new Error("Native witness has no independent calculation");
    const { left, right, unit } = calculation.specification;
    expect(
      screen.getByText(
        `${left.quantity} − ${right.quantity} = ${calculation.difference} ${unit}`,
      ),
    ).toBeVisible();
    expect(screen.getByText(/Excluded by the context limit/)).toBeVisible();
    for (const citation of sealed.candidate.citations) {
      await userEvent.click(
        screen.getByText(
          `${citation.source_type} · ${citation.doc_version_id}`,
        ),
      );
      expect(screen.getByText(citation.quote)).toBeVisible();
      expect(
        screen.getByText(citation.representation_ref.manifest_profile_sha256!),
      ).toBeVisible();
    }
  },
);
