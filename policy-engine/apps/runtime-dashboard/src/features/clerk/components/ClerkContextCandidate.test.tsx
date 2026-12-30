import { readFileSync } from "node:fs";
import { useSearchParams } from "react-router-dom";
import { screen, waitFor, within } from "@testing-library/react";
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
const proposalPath = `${requestPath}/proposal`;
const cancelPath = `${requestPath}/cancel`;
const ref = {
  artifact_id: "sha256:" + "1".repeat(64),
  manifest_profile_sha256: "sha256:" + "2".repeat(64),
  kind: "runtime.model_context.candidate",
  media_type: "application/json",
};
const proposal = {
  proposal_id: "proposal-01",
  digest: "sha256:" + "d".repeat(64),
  expires_at: new Date(Date.now() + 60_000).toISOString(),
  profile_id: "gonka_profile",
  provider: "gonka",
  model: "example-model",
  endpoint: "https://models.example.test/v1",
  purpose: "Prepare a context candidate for review",
  input_sha256: "sha256:" + "3".repeat(64),
  grant_sha256: "sha256:" + "4".repeat(64),
  binding_sha256: "sha256:" + "6".repeat(64),
  tariff_sha256: "sha256:" + "7".repeat(64),
  cap_usd: "0.25",
  max_request_usd: "0.10",
  source_classes: ["public_policy_evidence"],
  tools: [],
} satisfies components["schemas"]["ContextCandidateProposal"];
const confirmation = {
  proposal_id: proposal.proposal_id,
  digest: proposal.digest,
  profile_id: proposal.profile_id,
} satisfies components["schemas"]["ContextCandidateConfirmation"];
const blocked = {
  status: "blocked",
  reason: "model_context_scope_mismatch",
  explanation: "Payload outside the configured scope",
  citations: [],
  omissions: [],
  authoritative_for: [],
} satisfies components["schemas"]["ContextCandidateReading"];

const finiteComparison = {
  scope: "selected_finite_menu",
  case_id: "training-case",
  case_edition: "edition-2026-01",
  basis_sha256: "sha256:" + "a".repeat(64),
  basis_citation_id: "span-1",
  outcome_unit: "eligible people",
  cost_unit: "budget units",
  denominator: 80,
  target: 60,
  rows: [
    {
      budget_id: "budget-low",
      budget: "40",
      choice: {
        option_id: "option-a",
        reach: 57,
        cost: "38",
        shortfall: 3,
      },
    },
    { budget_id: "budget-high", budget: "60", choice: null },
  ],
} satisfies components["schemas"]["ContextBudgetComparison"];
const finiteCitation = {
  canonical_url: null,
  citation_id: "span-1",
  doc_version_id: "edition-2026-01",
  grant_event_sha256: "sha256:" + "b".repeat(64),
  locator: { anchor_kind: "table", schema_version: "1.0" },
  quote: "A finite menu and its stated budget limits.",
  representation_ref: {
    artifact_id: "sha256:" + "c".repeat(64),
    kind: "source_representation",
    manifest_profile_sha256: "sha256:" + "d".repeat(64),
    media_type: "application/json",
  },
  source_id: "menu-source",
  source_type: "official_table",
} satisfies components["schemas"]["ContextCitation"];
const finiteCandidate = {
  status: "candidate_unverified",
  explanation: "A candidate explanation tied to the menu.",
  context_sha256: finiteComparison.basis_sha256,
  citations: [finiteCitation],
  omissions: [],
  authoritative_for: [],
  finite_comparison: finiteComparison,
} satisfies components["schemas"]["ContextCandidateReading"];

function renderSwitchableCandidate(entry: string) {
  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json(TEST_AUTH_ME_RESPONSE),
    ),
  );

  function SwitchableCandidate() {
    const [params, setParams] = useSearchParams();
    const authz = useAuthz();
    return (
      <>
        <button
          type="button"
          onClick={() => {
            const next = new URLSearchParams(params);
            next.set("candidate", "sha256:" + "8".repeat(64));
            next.set("candidateProfile", "sha256:" + "9".repeat(64));
            setParams(next, { replace: true });
          }}
        >
          Switch selected candidate
        </button>
        {authz.status === "ready" ? <ClerkContextCandidate /> : null}
      </>
    );
  }

  renderWithProviders(<SwitchableCandidate />, { initialEntries: [entry] });
}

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

it("shows recomputed finite-menu budgets with their units and scope", async () => {
  server.use(http.get(requestPath, () => HttpResponse.json(finiteCandidate)));
  const query = new URLSearchParams({
    candidateCase: "training-case",
    candidate: ref.artifact_id,
    candidateProfile: ref.manifest_profile_sha256,
  });
  renderAuthorizedCandidate(`/?${query}`);

  const comparison = await screen.findByRole("region", {
    name: "Conditional comparison within the selected menu",
  });
  expect(
    within(comparison).getByText(
      "Limited to the selected menu and its source table. It does not establish real-world effects or publication readiness.",
    ),
  ).toBeVisible();
  expect(
    within(comparison).getByText("training-case · edition-2026-01"),
  ).toBeVisible();
  expect(within(comparison).getByText("span-1")).toBeVisible();
  expect(
    within(comparison).getByText(finiteComparison.basis_sha256),
  ).toBeVisible();
  expect(within(comparison).getByText("60 eligible people")).toBeVisible();
  expect(within(comparison).getByText("80 eligible people")).toBeVisible();
  expect(within(comparison).getByText("40 budget units")).toBeVisible();
  expect(within(comparison).getByText("option-a")).toBeVisible();
  expect(within(comparison).getByText("38 budget units")).toBeVisible();
  expect(within(comparison).getByText("57 eligible people")).toBeVisible();
  expect(within(comparison).getByText("3 eligible people")).toBeVisible();
  expect(
    within(comparison).getByText("No choice identified for this budget."),
  ).toBeVisible();
});

it("hides a finite-menu comparison when its source binding does not match", async () => {
  const unboundCandidate = {
    ...finiteCandidate,
    context_sha256: "sha256:" + "e".repeat(64),
  } satisfies components["schemas"]["ContextCandidateReading"];
  server.use(http.get(requestPath, () => HttpResponse.json(unboundCandidate)));
  const query = new URLSearchParams({
    candidateCase: "training-case",
    candidate: ref.artifact_id,
    candidateProfile: ref.manifest_profile_sha256,
  });
  renderAuthorizedCandidate(`/?${query}`);

  expect(await screen.findByText("Unverified model candidate")).toBeVisible();
  expect(
    screen.queryByRole("region", {
      name: "Conditional comparison within the selected menu",
    }),
  ).not.toBeInTheDocument();
});

it("clears a finite-menu comparison when selection changes to a withdrawn candidate", async () => {
  const requests: URL[] = [];
  const withdrawn = {
    ...finiteCandidate,
    status: "blocked",
    reason: "model_context_candidate_withdrawn",
  } satisfies components["schemas"]["ContextCandidateReading"];
  server.use(
    http.get(requestPath, ({ request }) => {
      const url = new URL(request.url);
      requests.push(url);
      return HttpResponse.json(
        url.searchParams.get("artifact_id") === ref.artifact_id
          ? finiteCandidate
          : withdrawn,
      );
    }),
  );
  const query = new URLSearchParams({
    candidateCase: "training-case",
    candidate: ref.artifact_id,
    candidateProfile: ref.manifest_profile_sha256,
  });
  renderSwitchableCandidate(`/?${query}`);
  expect(
    await screen.findByRole("region", {
      name: "Conditional comparison within the selected menu",
    }),
  ).toBeVisible();

  await userEvent.click(
    screen.getByRole("button", { name: "Switch selected candidate" }),
  );

  expect(await screen.findByText("Candidate blocked")).toBeVisible();
  expect(screen.getByText("model_context_candidate_withdrawn")).toBeVisible();
  expect(
    screen.queryByRole("region", {
      name: "Conditional comparison within the selected menu",
    }),
  ).not.toBeInTheDocument();
  expect(screen.queryByText("option-a")).not.toBeInTheDocument();
  expect(requests).toHaveLength(2);
  expect(requests[1]?.searchParams.get("artifact_id")).toBe(
    "sha256:" + "8".repeat(64),
  );
  expect(requests[1]?.searchParams.get("manifest_profile_sha256")).toBe(
    "sha256:" + "9".repeat(64),
  );
});

it("requires exact confirmation before the selected candidate reaches the provider", async () => {
  const requests: URL[] = [];
  let proposalRequestBody: string | undefined;
  let confirmationBody: unknown;
  server.use(
    http.post(proposalPath, async ({ request }) => {
      proposalRequestBody = await request.text();
      return HttpResponse.json(proposal);
    }),
    http.post(`${requestPath}/confirm`, async ({ request }) => {
      confirmationBody = await request.json();
      return HttpResponse.json(ref);
    }),
    http.get(requestPath, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json(blocked);
    }),
  );
  renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("button", { name: "Review provider proposal" }),
  );

  expect(
    await screen.findByRole("heading", {
      name: "Review the proposed case and route before sending",
    }),
  ).toBeVisible();
  expect(screen.getByText("training-case")).toBeVisible();
  expect(
    screen.getByText(
      "This preview shows fingerprints and source classes. It does not show the raw question or source excerpts.",
    ),
  ).toBeVisible();
  expect(proposalRequestBody).toBe("");
  expect(confirmationBody).toBeUndefined();
  expect(screen.getByText("https://models.example.test/v1")).toBeVisible();
  expect(screen.getByText("public_policy_evidence")).toBeVisible();
  expect(screen.getByText("None listed")).toBeVisible();
  expect(
    screen.getByText(/Provider retention and processing terms are unknown/u),
  ).toBeVisible();
  expect(
    screen.getByText(
      "The dashboard does not automatically resubmit this request after an unclear response.",
    ),
  ).toBeVisible();

  const confirmButton = screen.getByRole("button", {
    name: "Confirm this proposal and send one request",
  });
  expect(confirmButton).toBeDisabled();
  await user.click(
    screen.getByLabelText(
      "I reviewed this case, recipient, purpose, input and grant fingerprints, source classes, tool scope, and cost limits.",
    ),
  );
  expect(confirmButton).toBeEnabled();
  await user.click(confirmButton);

  expect(await screen.findByText("Candidate blocked")).toBeVisible();
  expect(screen.getByText("model_context_scope_mismatch")).toBeVisible();
  expect(screen.queryByText(blocked.explanation)).not.toBeInTheDocument();
  expect(screen.queryByText("Success")).not.toBeInTheDocument();
  expect(confirmationBody).toEqual(confirmation);
  expect(requests).toHaveLength(1);
  expect(requests[0]?.searchParams.get("artifact_id")).toBe(ref.artifact_id);
  expect(requests[0]?.searchParams.get("manifest_profile_sha256")).toBe(
    ref.manifest_profile_sha256,
  );
});

it("withholds confirmation for a proposal deadline without a zone", async () => {
  const unzoned = new Date(Date.now() + 86_400_000).toISOString().slice(0, -1);
  server.use(
    http.post(proposalPath, () =>
      HttpResponse.json({ ...proposal, expires_at: unzoned }),
    ),
  );
  renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("button", { name: "Review provider proposal" }),
  );
  expect(await screen.findByText(proposal.proposal_id)).toBeVisible();
  expect(screen.queryByText(unzoned)).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", {
      name: "Confirm this proposal and send one request",
    }),
  ).toBeDisabled();
  expect(
    screen.getAllByText(
      "This proposal has expired. Request a fresh proposal before sending.",
    ),
  ).not.toHaveLength(0);
});

it("rechecks proposal expiry at confirmation when a tab timer is delayed", async () => {
  const issuedAt = Date.now();
  const expiresAt = issuedAt + 60_000;
  const currentTime = vi.spyOn(Date, "now").mockReturnValue(issuedAt);
  let confirmationBody: unknown;
  server.use(
    http.post(proposalPath, () =>
      HttpResponse.json({
        ...proposal,
        expires_at: new Date(expiresAt).toISOString(),
      }),
    ),
    http.post(`${requestPath}/confirm`, async ({ request }) => {
      confirmationBody = await request.json();
      return HttpResponse.json(ref);
    }),
  );
  try {
    renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
    const user = userEvent.setup();
    await user.click(
      await screen.findByRole("button", { name: "Review provider proposal" }),
    );
    expect(await screen.findByText(proposal.proposal_id)).toBeVisible();
    await user.click(
      screen.getByLabelText(
        "I reviewed this case, recipient, purpose, input and grant fingerprints, source classes, tool scope, and cost limits.",
      ),
    );
    const confirmButton = screen.getByRole("button", {
      name: "Confirm this proposal and send one request",
    });
    expect(confirmButton).toBeEnabled();

    // A background tab can leave React state fresh after the wall clock passes
    // the deadline but before the expiry timer gets a turn.
    currentTime.mockReturnValue(expiresAt);
    await user.click(confirmButton);

    expect(confirmationBody).toBeUndefined();
    expect(confirmButton).toBeDisabled();
    expect(
      screen.getAllByText(
        "This proposal has expired. Request a fresh proposal before sending.",
      ),
    ).not.toHaveLength(0);
  } finally {
    currentTime.mockRestore();
  }
});

it("confirms the replacement proposal after the previous proposal expires", async () => {
  const issuedAt = Date.now();
  const previousExpiresAt = issuedAt + 30_000;
  const replacementExpiresAt = issuedAt + 90_000;
  const currentTime = vi.spyOn(Date, "now").mockReturnValue(issuedAt);
  const previousProposal = {
    ...proposal,
    proposal_id: "proposal-previous",
    digest: "sha256:" + "c".repeat(64),
    expires_at: new Date(previousExpiresAt).toISOString(),
  };
  const replacementProposal = {
    ...proposal,
    proposal_id: "proposal-replacement",
    digest: "sha256:" + "e".repeat(64),
    expires_at: new Date(replacementExpiresAt).toISOString(),
  };
  let proposalRequests = 0;
  let confirmationBody: unknown;
  server.use(
    http.post(proposalPath, () =>
      HttpResponse.json(
        proposalRequests++ === 0 ? previousProposal : replacementProposal,
      ),
    ),
    http.post(`${requestPath}/confirm`, async ({ request }) => {
      confirmationBody = await request.json();
      return HttpResponse.json(ref);
    }),
    http.get(requestPath, () => HttpResponse.json(blocked)),
  );
  try {
    renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
    const user = userEvent.setup();
    await user.click(
      await screen.findByRole("button", { name: "Review provider proposal" }),
    );
    expect(await screen.findByText(previousProposal.proposal_id)).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Request a fresh proposal" }),
    );
    expect(
      await screen.findByText(replacementProposal.proposal_id),
    ).toBeVisible();

    // The old expiry passes while its timer is delayed. The selected replacement
    // is still current and remains valid for this exact time.
    currentTime.mockReturnValue(previousExpiresAt);
    const exactConfirmation = screen.getByLabelText(
      "I reviewed this case, recipient, purpose, input and grant fingerprints, source classes, tool scope, and cost limits.",
    );
    expect(exactConfirmation).not.toBeChecked();
    await user.click(exactConfirmation);
    const confirmButton = screen.getByRole("button", {
      name: "Confirm this proposal and send one request",
    });
    expect(confirmButton).toBeEnabled();
    await user.click(confirmButton);

    expect(await screen.findByText("Candidate blocked")).toBeVisible();
    expect(confirmationBody).toEqual({
      proposal_id: replacementProposal.proposal_id,
      digest: replacementProposal.digest,
      profile_id: replacementProposal.profile_id,
    });
    expect(proposalRequests).toBe(2);
  } finally {
    currentTime.mockRestore();
  }
});

it("refuses confirmation when a proposal widens the case's empty tool scope", async () => {
  let confirmationBody: unknown;
  server.use(
    http.post(proposalPath, () =>
      HttpResponse.json({ ...proposal, tools: ["context_lookup"] }),
    ),
    http.post(`${requestPath}/confirm`, async ({ request }) => {
      confirmationBody = await request.json();
      return HttpResponse.json(ref);
    }),
  );
  renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("button", { name: "Review provider proposal" }),
  );
  await screen.findByText("context_lookup");
  expect(
    screen.getByText(
      "This case permits no tools. This proposal includes a tool scope and cannot be confirmed.",
    ),
  ).toBeVisible();
  await user.click(
    screen.getByLabelText(
      "I reviewed this case, recipient, purpose, input and grant fingerprints, source classes, tool scope, and cost limits.",
    ),
  );
  expect(
    screen.getByRole("button", {
      name: "Confirm this proposal and send one request",
    }),
  ).toBeDisabled();
  expect(confirmationBody).toBeUndefined();
});

it("sends the same exact confirmation for cancellation and explains its limit", async () => {
  let confirmationBody: unknown;
  let cancellationBody: unknown;
  let resolveSendStarted!: () => void;
  const sendStarted = new Promise<void>((resolve) => {
    resolveSendStarted = resolve;
  });
  server.use(
    http.post(proposalPath, () => HttpResponse.json(proposal)),
    http.post(`${requestPath}/confirm`, async ({ request }) => {
      confirmationBody = await request.json();
      resolveSendStarted();
      await new Promise((resolve) => setTimeout(resolve, 100));
      return HttpResponse.json(ref);
    }),
    http.post(cancelPath, async ({ request }) => {
      cancellationBody = await request.json();
      return HttpResponse.json({ cancelled: true });
    }),
  );
  renderAuthorizedCandidate("/?mode=clerk&candidateCase=training-case");
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("button", { name: "Review provider proposal" }),
  );
  await user.click(
    await screen.findByLabelText(
      "I reviewed this case, recipient, purpose, input and grant fingerprints, source classes, tool scope, and cost limits.",
    ),
  );
  await user.click(
    screen.getByRole("button", {
      name: "Confirm this proposal and send one request",
    }),
  );
  await sendStarted;
  expect(
    screen.getByText(
      "Cancellation asks Runtime to stop further work; it cannot undo requests already sent.",
    ),
  ).toBeVisible();
  await user.click(
    await screen.findByRole("button", { name: "Request cancellation" }),
  );

  expect(
    await screen.findByText(
      "Cancellation was accepted. It cannot undo a request already sent to a provider.",
    ),
  ).toBeVisible();
  expect(confirmationBody).toEqual(confirmation);
  expect(cancellationBody).toEqual(confirmation);
});

it("reads an exact artifact by GET and exposes producer, binding, and billing audit", async () => {
  const requests: URL[] = [];
  const audited = {
    status: "candidate_unverified",
    explanation: "Candidate text",
    context_sha256: "sha256:" + "5".repeat(64),
    completion: {
      finish_reason: "stop",
      empty: false,
      max_completion_tokens: 384,
      ceiling: "below",
    },
    citations: [],
    omissions: [],
    authoritative_for: [],
    audit: {
      created_at: "2026-11-30T10:00:00Z",
      model: "example-model",
      operation_binding_status: "bound",
      producer_event_id: "producer-event-01",
      physical_attempt_id: "physical-attempt-01",
      profile_id: "gonka_profile",
      billing_status: "unknown",
      billed_usd: null,
      provider_response_id: "provider-response-01",
      gateway_request_id: "gateway-request-01",
      rule_version: "context_candidate.v1",
    },
  } satisfies components["schemas"]["ContextCandidateReading"];
  server.use(
    http.get(requestPath, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json(audited);
    }),
    http.post(proposalPath, () => {
      throw new Error("An exact artifact read must not request a proposal");
    }),
    http.post(`${requestPath}/confirm`, () => {
      throw new Error("An exact artifact read must not contact the provider");
    }),
  );
  const query = new URLSearchParams({
    candidateCase: "training-case",
    candidate: ref.artifact_id,
    candidateProfile: ref.manifest_profile_sha256,
  });
  renderAuthorizedCandidate(`/?${query}`);
  const user = userEvent.setup();
  expect(await screen.findByText("Unverified model candidate")).toBeVisible();
  const completion = screen.getByRole("region", {
    name: "Provider completion observation",
  });
  expect(within(completion).getByText("Completed normally")).toBeVisible();
  expect(within(completion).getByText("No")).toBeVisible();
  expect(within(completion).getByText("Below requested limit")).toBeVisible();
  expect(within(completion).getByText("384")).toBeVisible();
  await user.click(screen.getByText("Model attempt and context version"));
  expect(await screen.findByText("Operation binding")).toBeVisible();
  expect(screen.getByText("Producer event")).toBeVisible();
  expect(screen.getByText("producer-event-01")).toBeVisible();
  expect(screen.getByText("physical-attempt-01")).toBeVisible();
  expect(screen.getByText("gonka_profile")).toBeVisible();
  expect(screen.getByText("Unknown")).toBeVisible();
  expect(screen.getByText("Not reported")).toBeVisible();
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0]?.searchParams.get("artifact_id")).toBe(ref.artifact_id);
  expect(requests[0]?.searchParams.get("manifest_profile_sha256")).toBe(
    ref.manifest_profile_sha256,
  );
});

it("shows completion observations for blocked responses without exposing their answer", async () => {
  const blockedWithCompletion = {
    status: "blocked",
    reason: "model_candidate_response_incomplete",
    explanation: "This partial model answer must remain hidden",
    citations: [],
    omissions: [],
    authoritative_for: [],
    completion: {
      finish_reason: "length",
      empty: false,
      max_completion_tokens: 384,
      ceiling: "at",
    },
  } satisfies components["schemas"]["ContextCandidateReading"];
  server.use(
    http.get(requestPath, () => HttpResponse.json(blockedWithCompletion)),
  );
  const query = new URLSearchParams({
    candidateCase: "training-case",
    candidate: ref.artifact_id,
    candidateProfile: ref.manifest_profile_sha256,
  });
  renderAuthorizedCandidate(`/?${query}`);

  expect(await screen.findByText("Candidate blocked")).toBeVisible();
  const completion = screen.getByRole("region", {
    name: "Provider completion observation",
  });
  expect(
    within(completion).getByText("Stopped at the length limit"),
  ).toBeVisible();
  expect(within(completion).getByText("At requested limit")).toBeVisible();
  expect(
    screen.queryByText(blockedWithCompletion.explanation),
  ).not.toBeInTheDocument();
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
    expect(screen.getByText(/Excluded by the context limit/u)).toBeVisible();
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
