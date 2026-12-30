import { readFileSync } from "node:fs";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { expect, it, vi } from "vitest";

import type { components } from "@/api/types";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { TEST_AUTH_ME_RESPONSE } from "@/test/fixtures/authMe";
import { server } from "@/test/msw/server";
import { renderWithProviders } from "@/test/render";

import { OpenSourceSearchPanel } from "./OpenSourceSearchPanel";

vi.mock("@/shared/lib/constants", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/lib/constants")>()),
  API_BASE_URL: "http://localhost",
}));

const now = "2026-12-03T10:00:00Z";
const liveWitnessPath = process.env.POLISYOS_L04_SOURCE_SEARCH_WITNESS;
const sharedAttempt = {
  observed_at: now,
  query_index: 0,
  locale: "uk",
  formulation: "counterevidence",
  search_limit: 5,
  candidates: [],
  provider_attempts: [],
} satisfies Pick<
  components["schemas"]["OpenSourceAttempt"],
  | "observed_at"
  | "query_index"
  | "locale"
  | "formulation"
  | "search_limit"
  | "candidates"
  | "provider_attempts"
>;

const receipt = {
  artifact_ref: {
    artifact_id: "sha256:" + "a".repeat(64),
    kind: "runtime.open_source_search",
    media_type: "application/json",
    manifest_profile_sha256: "sha256:" + "b".repeat(64),
  },
  report: {
    schema_version: "policyos.runtime.open_source_search.v1",
    report_id: "search-123",
    tenant_id: TEST_AUTH_ME_RESPONSE.tenant_id,
    cell_id: TEST_AUTH_ME_RESPONSE.cell_id,
    authority_purpose: "candidate_discovery",
    observed_at: "2026-12-03T11:30:00+01:00",
    missing_variable_count: 1,
    coverage: "partial",
    attempts: [
      {
        ...sharedAttempt,
        family: "legal",
        role: "legal_text_candidate",
        route: "lex.text_search",
        state: "hits",
        reason: "lex_effective_at_window_end",
        date_start: "2024-01-01",
        date_end: "2024-12-31",
        returned_count: 1,
        candidates: [
          {
            source_id: "lex-1",
            title: "Clean air ordinance",
            url: "https://law.example/ordinance?edition=2024",
            edition_id: "2024-edition",
            observed_date: "2024-08-15",
            reason: "local_lex_fact_candidate_at_requested_date",
          },
        ],
      },
      {
        ...sharedAttempt,
        family: "academic",
        role: "empirical_literature",
        route: "scholar.openalex",
        state: "hits",
        reason: "provider_returned_hits",
        returned_count: 1,
        candidates: [
          {
            source_id: "study-1",
            title: "Counterevidence article",
            url: "https://scholar.example/article",
            reason: "provider_keyword_match",
          },
        ],
      },
      {
        ...sharedAttempt,
        family: "web",
        role: "background_reference",
        route: "scholar.wikipedia",
        state: "unavailable",
        reason: "search_provider_failed",
      },
      {
        ...sharedAttempt,
        family: "catalog",
        role: "dataset_discovery",
        route: "data_forge.fabric_catalog",
        state: "forbidden",
        reason: "exact_public_query_grant_missing",
      },
      {
        ...sharedAttempt,
        query_index: 1,
        family: "academic",
        role: "empirical_literature",
        route: "scholar.openalex",
        state: "bounded_no_hit",
        reason: "provider_returned_no_hits",
        returned_count: 0,
      },
      {
        ...sharedAttempt,
        family: "media",
        role: "media_report_candidate",
        route: "gdelt",
        state: "hits",
        reason: "provider_returned_hits",
        returned_count: 1,
        candidates: [
          {
            source_id: "report-1",
            title: "News coverage of the air ordinance",
            url: "https://news.example/air-ordinance",
            reason: "provider_keyword_match",
          },
        ],
      },
      {
        ...sharedAttempt,
        family: "social",
        role: "public_discussion_candidate",
        route: "hacker-news",
        state: "incomplete",
        reason: "provider_did_not_apply_geographic_scope",
        returned_count: 1,
        candidates: [
          {
            source_id: "discussion-1",
            title: "Discussion about the air ordinance",
            url: "https://discussion.example/air-ordinance",
            reason: "provider_keyword_match",
          },
        ],
      },
    ],
  },
} satisfies components["schemas"]["OpenSourceSearchResponse"];

function authorizeDiscovery() {
  window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
  server.use(
    http.get("*/api/v1/auth/me", () =>
      HttpResponse.json({
        ...TEST_AUTH_ME_RESPONSE,
        permissions: [
          ...TEST_AUTH_ME_RESPONSE.permissions,
          "evidence.discover",
        ],
      }),
    ),
  );
}

it("submits a scoped question and preserves successful, denied, failed, and empty routes separately", async () => {
  const user = userEvent.setup();
  authorizeDiscovery();
  let request: unknown;
  let cache: RequestCache | undefined;
  server.use(
    http.post(
      "*/api/v1/evidence/source-search",
      async ({ request: incoming }) => {
        request = await incoming.json();
        cache = incoming.cache;
        return HttpResponse.json(receipt);
      },
    ),
  );
  renderWithProviders(<OpenSourceSearchPanel />);
  await user.type(
    await screen.findByLabelText("Research question"),
    "Does a low-emission zone work?",
  );
  await user.type(screen.getByLabelText("Jurisdiction code"), "ua");
  await user.click(screen.getByText("Search options"));
  await user.type(
    screen.getByLabelText("Registered source IDs, comma-separated"),
    "registered-a",
  );
  await user.click(screen.getByRole("button", { name: "Add query variant" }));
  const variant = within(
    screen.getByRole("group", { name: "Query variant 1" }),
  );
  await user.type(
    variant.getByLabelText("Search terms"),
    "зона низьких викидів без ефекту",
  );
  await user.clear(variant.getByLabelText("Search language code"));
  await user.type(variant.getByLabelText("Search language code"), "uk");
  await user.selectOptions(
    variant.getByLabelText("Formulation"),
    "counterevidence",
  );
  await user.click(variant.getByRole("checkbox", { name: "News media" }));
  await user.click(
    variant.getByRole("checkbox", { name: "Public discussions" }),
  );
  await user.click(screen.getByRole("button", { name: "Search sources" }));

  expect(await screen.findByRole("status")).toHaveTextContent(
    "Partial coverage · 7 selected routes",
  );
  expect(request).toMatchObject({
    question: "Does a low-emission zone work?",
    jurisdiction: "UA",
    added_source_ids: ["registered-a"],
    variants: [
      {
        query: "зона низьких викидів без ефекту",
        locale: "uk",
        formulation: "counterevidence",
        families: ["academic", "web", "catalog", "legal", "media", "social"],
      },
    ],
  });
  expect(cache).toBe("no-store");
  expect(screen.getByText("Legal text candidate")).toBeInTheDocument();
  expect(screen.getAllByText("Empirical literature")).toHaveLength(2);
  expect(screen.getByText("No match in the checked scope")).toBeInTheDocument();
  expect(screen.getByText("Source unavailable")).toBeInTheDocument();
  expect(screen.getByText("Search not authorized")).toBeInTheDocument();
  expect(screen.getByText("Media report candidate")).toBeInTheDocument();
  expect(screen.getByText("Public discussion candidate")).toBeInTheDocument();
  expect(screen.getByText("Incomplete results")).toBeInTheDocument();
  expect(
    screen.getAllByText("Result count unobserved", { exact: false }),
  ).toHaveLength(2);
  expect(
    screen.getByRole("link", { name: "Clean air ordinance" }),
  ).toHaveAttribute("href", "https://law.example/ordinance?edition=2024");
  expect(
    screen.getAllByLabelText("Attempt observed at: 2026-12-03T10:00:00Z"),
  ).toHaveLength(7);
  expect(
    screen.getByText(/From date: 2024-01-01 · Through date: 2024-12-31/),
  ).toBeInTheDocument();
  expect(screen.getByText(/Source date: 2024-08-15/)).toBeInTheDocument();
  await user.click(screen.getByText("Exact search report"));
  expect(
    screen.getByLabelText("Report observed at: 2026-12-03T11:30:00+01:00"),
  ).toBeInTheDocument();
});

it("shows unknown when report or attempt observation time has no explicit zone", async () => {
  const user = userEvent.setup();
  authorizeDiscovery();
  const malformedReceipt: components["schemas"]["OpenSourceSearchResponse"] = {
    ...receipt,
    report: {
      ...receipt.report,
      observed_at: "2026-12-03T11:30:00",
      attempts: receipt.report.attempts.map((attempt, index) =>
        index === 0 ? { ...attempt, observed_at: "not-an-instant" } : attempt,
      ),
    },
  };
  server.use(
    http.post("*/api/v1/evidence/source-search", () =>
      HttpResponse.json(malformedReceipt),
    ),
  );

  renderWithProviders(<OpenSourceSearchPanel />);
  await user.type(
    await screen.findByLabelText("Research question"),
    "housing policy",
  );
  await user.click(screen.getByRole("button", { name: "Search sources" }));
  expect(await screen.findByRole("status")).toBeInTheDocument();
  expect(
    screen.getByLabelText("Attempt observed at: Unknown"),
  ).toBeInTheDocument();
  await user.click(screen.getByText("Exact search report"));
  expect(
    screen.getByLabelText("Report observed at: Unknown"),
  ).toBeInTheDocument();
  expect(screen.queryByText("2026-12-03T11:30:00")).not.toBeInTheDocument();
});

it.runIf(Boolean(liveWitnessPath))(
  "reads the retained native mixed coverage report in Atlas",
  async () => {
    if (!liveWitnessPath)
      throw new Error("Expected a native mixed coverage report path");
    const wire = readFileSync(liveWitnessPath, "utf8");
    const payload = JSON.parse(
      wire,
    ) as components["schemas"]["OpenSourceSearchResponse"];
    authorizeDiscovery();
    server.use(
      http.post(
        "*/api/v1/evidence/source-search",
        () =>
          new HttpResponse(wire, {
            headers: { "Content-Type": "application/json" },
          }),
      ),
    );

    const user = userEvent.setup();
    renderWithProviders(<OpenSourceSearchPanel />);
    await user.type(
      await screen.findByLabelText("Research question"),
      "What evidence exists on low emission zones?",
    );
    await user.click(screen.getByRole("button", { name: "Search sources" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Partial coverage",
    );
    expect(screen.getAllByText("Candidates found").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Source unavailable").length).toBeGreaterThan(0);
    expect(
      screen.getByText(payload.artifact_ref.artifact_id),
    ).toBeInTheDocument();
    const expectedRouteCount = payload.report.attempts.length;
    expect(screen.getByRole("status")).toHaveTextContent(
      `${expectedRouteCount} selected routes`,
    );
    expect(screen.queryAllByText("Media report candidate")).toHaveLength(
      payload.report.attempts.filter((attempt) => attempt.family === "media")
        .length,
    );
    expect(screen.queryAllByText("Public discussion candidate")).toHaveLength(
      payload.report.attempts.filter((attempt) => attempt.family === "social")
        .length,
    );
    const publishers = payload.report.attempts
      .filter((attempt) => attempt.family === "media")
      .flatMap((attempt) => attempt.candidates)
      .filter((candidate) => candidate.url && candidate.citation)
      .map((candidate) => ({
        href: candidate.url,
        title: candidate.title,
        citation: candidate.citation ?? "",
      }));
    const resultRows = screen.getAllByRole("listitem");
    for (const { href, title, citation } of publishers) {
      const attributedRow = resultRows.some((row) => {
        const candidateRow = within(row);
        if (candidateRow.queryAllByRole("listitem").length) return false;
        const link = candidateRow.queryByRole("link", {
          name: title,
        });
        return (
          link?.getAttribute("href") === href &&
          candidateRow.queryByText(citation, { exact: false }) !== null
        );
      });
      expect(attributedRow).toBe(true);
    }
  },
);
