import { fireEvent, render, screen, within } from "@testing-library/react";
import { vi } from "vitest";

const { useCapabilitySearchMock } = vi.hoisted(() => ({
  useCapabilitySearchMock: vi.fn(),
}));

vi.mock("@/api/hooks/useCapabilitySearch", async () => {
  const actual = await vi.importActual<
    typeof import("@/api/hooks/useCapabilitySearch")
  >("@/api/hooks/useCapabilitySearch");
  return { ...actual, useCapabilitySearch: useCapabilitySearchMock };
});

import { LocaleProvider, useI18n } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import {
  createCapabilitySearchRequest,
  fetchCapabilitySearch,
  type CapturedCapabilitySearch,
} from "@/api/hooks/useCapabilitySearch";
import { decodeCapabilityDiscoveryDom } from "@/features/evidence/export/capabilityDiscoveryTwin";

import { CapabilityDiscoveryPanel } from "./CapabilityDiscoveryPanel";

describe("CapabilityDiscoveryPanel", () => {
  it.each(["REVIEWER", "EXPERT"] as const)(
    "renders typed negative reasons for the %s audience",
    async (audience) => {
      const request = {
        ...createCapabilitySearchRequest("candidate", "panel-test"),
        audience,
      };
      const itemTime = {
        freshness: "current",
        observed_at: "2026-08-26T01:00:00Z",
        valid_from: "2026-08-26T00:00:00Z",
        valid_until: "2026-08-27T00:00:00Z",
      } as const;
      const discoveryTime = {
        freshness: "stale",
        observed_at: "2026-08-24T04:00:00Z",
        valid_from: "2026-08-24T03:00:00Z",
        valid_until: "2026-08-25T03:00:00Z",
      } as const;
      const executionTime = {
        freshness: "current",
        observed_at: "2026-08-26T07:00:00Z",
        valid_from: "2026-08-26T06:00:00Z",
        valid_until: "2026-08-27T06:00:00Z",
      } as const;
      const authorityTime = {
        freshness: "unknown",
        observed_at: "2026-08-26T10:00:00Z",
        valid_from: "2026-08-26T09:00:00Z",
        valid_until: null,
      } as const;
      const digest = "sha256:" + "a".repeat(64);
      const response = {
        audience,
        authority_purpose: request.search.authority_purpose,
        frontier: {
          candidates: [],
          completeness_status: "complete",
          corpus_kind: "fixture",
          corpus_path: "fixture://capabilities",
          corpus_ref: "fixture-capabilities",
          corpus_snapshot_hash: digest,
          evaluated_count: 1,
          index_version_refs: [],
          indexes_used: [],
          incompleteness_reasons: [],
          no_hit_frontier: [],
          query_expansion_traces: [],
          rejected_candidates: [],
          replay_command: "replay capability panel test",
          replay_expected_output_hash: digest,
          replay_key: "panel-test-replay",
          request_ref: "panel-test",
          requested_count: 1,
          returned_count: 1,
          schema_version: "policyos.core.contracts.search.v1",
        },
        meta: {
          generated_at: "2026-08-26T18:00:00Z",
          request_id: request.search.request_id,
          source_kinds: ["core_run"],
        },
        provenance_refs: ["index-receipt"],
        request,
        request_digest: digest,
        results: [
          {
            authoritative_for: [],
            authority_purpose: request.search.authority_purpose,
            authority_result: {
              authority_purpose: request.search.authority_purpose,
              producer_ref: "authority-owner",
              provenance_refs: ["authority-receipt"],
              reason_codes: ["not_established"],
              state: "bridge_missing",
              time: authorityTime,
            },
            capability_ref: "test-capability",
            content_digest: digest,
            description: "A generic candidate",
            discovery_result: {
              producer_ref: "index-owner",
              provenance_refs: ["index-receipt"],
              reason_codes: ["index_stale"],
              state: "index_stale",
              time: discoveryTime,
            },
            execution_result: {
              producer_ref: "execution-owner",
              provenance_refs: ["execution-receipt"],
              reason_codes: ["operation_missing"],
              state: "operation_missing",
              time: executionTime,
            },
            label: "Candidate",
            may_not_use_for: ["authority"],
            provenance_refs: ["index-receipt", "execution-receipt"],
            resource_kind: "agent",
            rule_version: request.search.rule_version,
            schema_version: "policyos.capability_discovery.v1",
            time: itemTime,
          },
        ],
        rule_version: request.search.rule_version,
        schema_version: "policyos.capability_discovery.v1",
        time: {
          ...itemTime,
          observed_at: "2026-08-26T15:00:00Z",
          valid_from: "2026-08-26T14:00:00Z",
          valid_until: "2026-08-27T14:00:00Z",
        },
      } satisfies CapturedCapabilitySearch["response"];
      const data = await fetchCapabilitySearch(
        request,
        async () =>
          new Response(JSON.stringify(response), {
            headers: { "Content-Type": "application/json" },
          }),
        "http://runtime.test",
      );
      useCapabilitySearchMock.mockReturnValue({
        data,
        isError: false,
        isLoading: false,
      });

      render(
        <LocaleProvider>
          <CapabilityDiscoveryPanel request={request} />
        </LocaleProvider>,
      );

      expect(screen.getByRole("status")).toHaveTextContent(
        "Candidate search returned 1 result. Search coverage is complete.",
      );
      expect(
        within(
          screen.getByRole("region", { name: "Capability request" }),
        ).getByText(audience, {
          selector: "[data-capability-request-audience]",
        }),
      ).toBeVisible();

      const reasons = screen.getByRole("list", {
        name: "Capability posture proofs",
      });
      expect(reasons).toHaveTextContent("discovery: index_stale");
      expect(reasons).toHaveTextContent("execution: operation_missing");
      expect(reasons).toHaveTextContent("authority: bridge_missing");
      expect(reasons).toHaveTextContent("reasons: not_established");
      expect(screen.getByText("Candidate · bridge_missing")).toBeVisible();

      const panel = screen.getByTestId("capability-discovery-panel");
      const scopedTimes = [
        ["item", itemTime],
        ["discovery", discoveryTime],
        ["execution", executionTime],
        ["authority", authorityTime],
      ] as const;
      for (const [scope, time] of scopedTimes) {
        const displayed = within(panel).getByText(
          "Observed at: " + time.observed_at,
          { exact: false, selector: '[data-capability-time="' + scope + '"]' },
        );
        expect(displayed).toHaveTextContent("Valid from: " + time.valid_from);
        expect(displayed).toHaveTextContent(
          "Valid until: " + (time.valid_until ?? "Unavailable"),
        );
      }
      expect(screen.getByText("Epoch not established")).toHaveAttribute(
        "data-epoch-presentation",
        "nonreceipt",
      );
      expect(decodeCapabilityDiscoveryDom(panel)).toEqual(data.response);

      fireEvent.change(screen.getByLabelText("Search capabilities"), {
        target: { value: "new owner term" },
      });
      expect(useCapabilitySearchMock).toHaveBeenLastCalledWith(
        expect.objectContaining({
          search: expect.objectContaining({
            construct_refs: ["new owner term"],
            query_text: "new owner term",
          }),
        }),
        undefined,
      );
    },
  );

  it("fails closed instead of retaining a stale executable packet after an error", () => {
    useCapabilitySearchMock.mockReturnValue({
      data: {
        rawBytes: new Uint8Array([1]),
        response: {
          frontier: {
            candidates: [],
            completeness_status: "complete",
            evaluated_count: 1,
            incompleteness_reasons: [],
            index_version_refs: ["stale-epoch"],
            indexes_used: ["owner"],
            no_hit_frontier: [],
            rejected_candidates: [],
            requested_count: 1,
            returned_count: 1,
          },
          results: [
            {
              authority_result: { state: "bridge_missing" },
              capability_ref: "stale-executable",
              discovery_result: { state: "discoverable" },
              execution_result: { state: "executable" },
              label: "Stale executable",
            },
          ],
        },
      },
      isError: true,
      isLoading: false,
    });

    render(
      <LocaleProvider>
        <CapabilityDiscoveryPanel
          request={createCapabilitySearchRequest("candidate", "panel-error")}
        />
      </LocaleProvider>,
    );

    expect(screen.getByRole("status")).toHaveTextContent(
      "Capability discovery is unavailable.",
    );
    expect(screen.queryByText("Stale executable")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Download search results (JSON)" }),
    ).not.toBeInTheDocument();
  });

  it("announces loading while the selected search is pending", () => {
    useCapabilitySearchMock.mockReturnValue({
      data: undefined,
      isError: false,
      isLoading: true,
    });
    render(
      <LocaleProvider>
        <CapabilityDiscoveryPanel
          request={createCapabilitySearchRequest("candidate", "panel-loading")}
        />
      </LocaleProvider>,
    );
    expect(screen.getByRole("status")).toHaveTextContent(/loading/i);
    expect(screen.queryByText(/candidate search returned/i)).toBeNull();
  });

  it("rebinds an already-mounted panel to a palette-selected owner ref", () => {
    useCapabilitySearchMock.mockReturnValue({
      data: undefined,
      isError: false,
      isLoading: false,
    });
    const view = render(
      <LocaleProvider>
        <CapabilityDiscoveryPanel
          request={createCapabilitySearchRequest("evidence", "panel-rebind")}
        />
      </LocaleProvider>,
    );

    view.rerender(
      <LocaleProvider>
        <CapabilityDiscoveryPanel
          request={createCapabilitySearchRequest(
            "capability:generated:owner-row",
            "panel-rebind",
          )}
        />
      </LocaleProvider>,
    );

    expect(screen.getByLabelText("Search capabilities")).toHaveValue(
      "capability:generated:owner-row",
    );
    expect(useCapabilitySearchMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        search: expect.objectContaining({
          construct_refs: ["capability:generated:owner-row"],
          query_text: "capability:generated:owner-row",
        }),
      }),
      undefined,
    );

    fireEvent.change(screen.getByLabelText("Search capabilities"), {
      target: { value: "" },
    });
    expect(useCapabilitySearchMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        search: expect.objectContaining({
          budget: expect.objectContaining({ match_all: true }),
          construct_refs: ["*"],
          query_text: "*",
        }),
      }),
      undefined,
    );
  });
});

function LocaleSwitch() {
  const { setLocale } = useI18n();
  return <button onClick={() => setLocale("uk")}>Switch to Ukrainian</button>;
}

describe("capability discovery localization", () => {
  beforeEach(() => window.localStorage.setItem(LOCALE_STORAGE_KEY, "en"));
  afterEach(() => window.localStorage.removeItem(LOCALE_STORAGE_KEY));
  it.each([
    {
      status: "complete_no_match",
      reason: null,
      english: "No capabilities matched this search.",
      ukrainian: "За цим запитом можливостей не знайдено.",
    },
    {
      status: "recall_unmeasured",
      reason: "recall_unmeasured",
      english: "Search coverage is unknown.",
      ukrainian: "Охоплення пошуку невідоме.",
    },
    {
      status: "budget_cutoff",
      reason: "budget_cutoff",
      english: "Search coverage is partial.",
      ukrainian: "Пошук охопив лише частину джерел.",
    },
  ] as const)(
    "announces zero with the declared $status coverage",
    ({ english, reason, status, ukrainian }) => {
      const request = createCapabilitySearchRequest(
        "owner term",
        "localized-panel",
      );
      useCapabilitySearchMock.mockReturnValue({
        data: {
          rawBytes: new Uint8Array(),
          response: {
            request,
            results: [],
            frontier: {
              candidates: [],
              rejected_candidates: [],
              completeness_status: status,
              incompleteness_reasons: reason === null ? [] : [reason],
              evaluated_count: 0,
              requested_count: 1,
              returned_count: 0,
              actual_cutoff: null,
              indexes_used: [],
              index_version_refs: [],
              no_hit_frontier: [],
            },
          },
        },
        isError: false,
        isLoading: false,
      });

      render(
        <LocaleProvider>
          <LocaleSwitch />
          <CapabilityDiscoveryPanel request={request} />
        </LocaleProvider>,
      );
      expect(
        screen.getByRole("region", { name: "Capability request" }),
      ).toBeVisible();
      const announcement = screen.getByRole("status");
      expect(announcement).toBeVisible();
      expect(announcement).toHaveTextContent(
        "Candidate search returned 0 results",
      );
      expect(announcement).toHaveTextContent(english);
      expect(announcement).not.toHaveTextContent(status);
      expect(
        announcement.textContent?.includes(
          "No capabilities matched this search.",
        ),
      ).toBe(status === "complete_no_match");

      fireEvent.click(
        screen.getByRole("button", { name: "Switch to Ukrainian" }),
      );

      expect(
        screen.getByRole("region", { name: "Запит можливостей" }),
      ).toBeVisible();
      expect(
        screen.getByRole("list", {
          name: "Прив’язки повного пакета відповіді",
        }),
      ).toBeVisible();
      expect(announcement).toHaveTextContent(
        "Пошук кандидатів повернув 0 результатів",
      );
      expect(announcement).toHaveTextContent(ukrainian);
      expect(announcement).not.toHaveTextContent(status);
      const frontier = within(
        screen.getByRole("region", { name: "Охоплення пошуку" }),
      );
      expect(
        frontier.getByText(status, {
          selector: "[data-capability-completeness-status]",
        }),
      ).toBeVisible();
      const diagnostics = frontier.queryAllByText(/.+/, {
        selector: "[data-capability-incompleteness-reason]",
      });
      expect(diagnostics.map((item) => item.textContent)).toEqual(
        reason === null ? [] : [reason],
      );
    },
  );
});
