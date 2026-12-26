import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { runtimeApiClient } from "@/api/client";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";

import RunFeedbackPanel from "./RunFeedbackPanel";

const human = "runtime_quality.agent_action_human_decision";
function ref(kind: string, digit: string) {
  return {
    artifact_id: "sha256:" + digit.repeat(64),
    kind,
    media_type: "application/json",
    manifest_profile_sha256: "sha256:" + "e".repeat(64),
  };
}
function record(status = "scheduled", consentDigit = "2") {
  const packet = ref("scientist.decision_packet", "1");
  return {
    meta: {
      generated_at: "2026-12-05T11:00:00Z",
      request_id: "read-feedback",
      source_kinds: ["core_run"],
    },
    feedback: {
      run_id: "attempt-1",
      decision_packet_ref: packet,
      decision_validity: {
        reasons: [
          "legacy_packet_missing_validity_envelope",
          "superseded_by:internal_ref",
          "unfamiliar_code",
        ],
        lifecycle: {
          monitoring_consent: {
            status,
            consent_record_ref: ref(human, consentDigit),
            terms: {
              decision_packet_ref: { ...packet },
              expires_at: "2026-12-12T15:30:00Z",
            },
            cost_assessment_ref: ref(
              "scientist.decision_monitoring_cost_assessment",
              "3",
            ),
            revocation_record_ref:
              status === "revoked" ? ref(human, "4") : null,
          },
          scheduled_jobs: [{ scheduled_for: "2026-12-06T09:00:00Z" }],
        },
      },
      readout: {
        status: "review_required",
        next_actions: [
          "review_source_basis",
          "authorize_reissue",
          "future_unknown",
        ],
        limitations: ["monitoring_report_lineage_not_established"],
        monitoring_subscription_status: "not_established",
        last_checked_at: "2026-12-01T10:00:00Z",
        actual_cost_status: "not_established",
        actual_cost: "99.99",
        next_review_at: null,
      },
    },
  };
}
function reply(data: unknown) {
  return {
    data,
    error: undefined,
    response: new Response(JSON.stringify(data)),
  };
}
function mount() {
  const user = userEvent.setup();
  const page = (runId: string) => (
    <LocaleProvider>
      <RunFeedbackPanel runId={runId} />
    </LocaleProvider>
  );
  const { rerender } = render(page("attempt-1"));
  return {
    check: () => user.click(screen.getByRole("button")),
    switchRun: () => rerender(page("attempt-2")),
  };
}
afterEach(() => {
  vi.restoreAllMocks();
  localStorage.removeItem(LOCALE_STORAGE_KEY);
});

describe("selected decision monitoring record", () => {
  it("separates consent, subscription, result, check time, and next review and withholds cached reactivation", async () => {
    const request = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(reply(record()) as never)
      .mockResolvedValueOnce(reply(record("revoked")) as never)
      .mockResolvedValueOnce(reply(record()) as never)
      .mockResolvedValueOnce(reply(record("scheduled", "5")) as never)
      .mockRejectedValueOnce(new Error("unavailable"));
    const view = mount();
    expect(request).not.toHaveBeenCalled();
    await view.check();
    expect(
      await screen.findByText("Cost assessed. Execution unconfirmed."),
    ).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith(
      "/api/v1/debug/runs/{run_id}/feedback",
      expect.objectContaining({
        params: { path: { run_id: "attempt-1" } },
        cache: "no-store",
      }),
    );
    expect(screen.getByText("Review required")).toBeInTheDocument();
    expect(screen.getByText("Not established")).toBeInTheDocument();
    expect(screen.getByText("No confirmed date")).toBeInTheDocument();
    expect(screen.getByText(/could not be linked/)).toBeInTheDocument();
    expect(screen.getByText(/This older decision/)).toHaveTextContent(
      "A newer decision replaced this one.",
    );
    expect(screen.getByText(/additional reason/)).toBeInTheDocument();
    expect(
      screen.queryByText(/legacy_packet|internal_ref|unfamiliar_code/),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/Review the underlying sources/)).toHaveTextContent(
      "Seek separate authorization",
    );
    expect(screen.queryByText(/future_unknown/)).not.toBeInTheDocument();
    expect(screen.getByText("2026-12-01T10:00:00Z")).toBeInTheDocument();
    expect(
      screen.getByText(/actual spending are unconfirmed/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/99\.99|2026-12-06/)).not.toBeInTheDocument();
    await view.check();
    expect(await screen.findByText("Consent revoked")).toBeInTheDocument();
    expect(screen.queryByText(/Cost assessed/)).not.toBeInTheDocument();
    expect(screen.getByText("Review required")).toBeInTheDocument();
    expect(screen.getByText("2026-12-01T10:00:00Z")).toBeInTheDocument();
    expect(screen.getByText("Not established")).toBeInTheDocument();
    expect(screen.getByText("No confirmed date")).toBeInTheDocument();
    await view.check();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText("Consent revoked")).not.toBeInTheDocument();
    expect(screen.queryByText(/Cost assessed/)).not.toBeInTheDocument();
    await view.check();
    expect(
      await screen.findByText("Cost assessed. Execution unconfirmed."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Consent revoked")).not.toBeInTheDocument();
    expect(screen.getByText("Not established")).toBeInTheDocument();
    expect(screen.getByText("No confirmed date")).toBeInTheDocument();
    await view.check();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText(/Cost assessed/)).not.toBeInTheDocument();
    expect(screen.queryByText("2026-12-01T10:00:00Z")).not.toBeInTheDocument();
  });

  it("withholds pre-expiry consent while preserving review evidence at the time boundary", async () => {
    const data = record();
    data.feedback.decision_validity.lifecycle.monitoring_consent.terms.expires_at =
      data.meta.generated_at;
    vi.spyOn(runtimeApiClient, "GET").mockResolvedValueOnce(
      reply(data) as never,
    );
    await mount().check();
    expect(
      await screen.findByText(/Consent has reached its expiry/),
    ).toBeInTheDocument();
    expect(screen.getByText("Review required")).toBeInTheDocument();
    expect(screen.queryByText(/Cost assessed/)).not.toBeInTheDocument();
  });
  it.each([
    [
      "another run",
      (r: ReturnType<typeof record>) => {
        r.feedback.run_id = "other";
      },
    ],
    [
      "different packet profile",
      (r: ReturnType<typeof record>) => {
        r.feedback.decision_packet_ref.manifest_profile_sha256 =
          "sha256:" + "f".repeat(64);
      },
    ],
    [
      "no cost assessment",
      (r: ReturnType<typeof record>) => {
        Object.assign(
          r.feedback.decision_validity.lifecycle.monitoring_consent,
          { cost_assessment_ref: null },
        );
      },
    ],
    [
      "revoked without record",
      (r: ReturnType<typeof record>) => {
        r.feedback.decision_validity.lifecycle.monitoring_consent.status =
          "revoked";
      },
    ],
  ] as const)("withholds an inconsistent read for %s", async (_, damage) => {
    const data = record();
    damage(data);
    vi.spyOn(runtimeApiClient, "GET").mockResolvedValueOnce(
      reply(data) as never,
    );
    await mount().check();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(
      screen.queryByText(/Cost assessed|Consent revoked/),
    ).not.toBeInTheDocument();
  });

  it("reports an absent consent separately from an unavailable record and clears it on run change", async () => {
    const data = record();
    Object.assign(data.feedback.decision_validity.lifecycle, {
      monitoring_consent: null,
    });
    const request = vi
      .spyOn(runtimeApiClient, "GET")
      .mockResolvedValueOnce(reply(data) as never);
    const view = mount();
    await view.check();
    expect(await screen.findByText("No consent on record")).toBeInTheDocument();
    view.switchRun();
    expect(screen.queryByText("No consent on record")).not.toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(1);
  });
  it("reports expired consent in Ukrainian without offering to dispatch work", async () => {
    localStorage.setItem(LOCALE_STORAGE_KEY, "uk");
    const data = record("expired");
    data.feedback.decision_validity.lifecycle.monitoring_consent.terms.expires_at =
      data.meta.generated_at;
    vi.spyOn(runtimeApiClient, "GET").mockResolvedValueOnce(
      reply(data) as never,
    );
    await mount().check();
    expect(
      await screen.findByText("Строк дії згоди минув"),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("button")).toHaveLength(1);
  });
});
