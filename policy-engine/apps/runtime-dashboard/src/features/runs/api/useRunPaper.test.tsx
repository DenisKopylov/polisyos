import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";

import type { components } from "@/api/types";
import { queryKeys } from "@/api/queryKeys";
import { candidateCapacityPacketFixture } from "@/test/fixtures/candidateCapacity";
import {
  authorityAbstainingRunPaperPacketFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";

import {
  fetchRunPaper,
  narrowCapturedRunPaper,
  runPaperQueryOptions,
  runPaperQueryPolicy,
  useRunPaper,
} from "./useRunPaper";
import type { RunPaperDesignRecordBinding } from "./useRunPaper";

describe("run paper governed adapter", () => {
  it("rejects a replay tuple detached from its original manifest or projection", () => {
    const packet = candidateCapacityPacketFixture();
    const changed = `sha256:${"9".repeat(64)}`;
    const pins = packet.replay_pins;
    for (const unbound of [
      { ...packet, source: null },
      { ...packet, source: { ...packet.source, manifest_ref: null } },
      { ...packet, replay_pins: { ...pins, manifest_artifact_id: changed } },
      { ...packet, replay_pins: { ...pins, manifest_schema_version: "0.0.1" } },
      {
        ...packet,
        replay_pins: { ...pins, paper_projection_rule_version: "other" },
      },
      { ...packet, replay_pins: { ...pins, paper_projection_hash: changed } },
      {
        ...packet,
        projection_hash: "",
        replay_pins: { ...pins, paper_projection_hash: "" },
      },
    ]) {
      expect(() =>
        narrowCapturedRunPaper("run-1", unbound, new Uint8Array([1])),
      ).toThrow(/replay/);
    }
  });

  it("accepts the linked candidate capacity and refuses malformed or unbound variants", () => {
    const packet = candidateCapacityPacketFixture();
    const bytes = new Uint8Array([1]);
    expect(
      narrowCapturedRunPaper("run-1", packet, bytes).packet.case_record
        .availability,
    ).toBe("candidate_capacity");
    const caseRecord = packet.case_record;
    if (caseRecord.availability !== "candidate_capacity") {
      throw new Error("Fixture must carry the candidate capacity case arm");
    }
    const missingBasis = { ...caseRecord } as unknown as Record<
      string,
      unknown
    >;
    delete missingBasis.measurement_basis;
    const invalidCases: unknown[] = [
      missingBasis,
      { ...caseRecord, authority_purpose: "governed" },
      { ...caseRecord, selected_program_id: `sha256:${"a".repeat(64)}` },
      { ...caseRecord, frame_scope_ref: "unbound" },
      {
        ...caseRecord,
        search_ref: { ...caseRecord.search_ref, artifact_id: "not-a-digest" },
      },
      {
        ...caseRecord,
        framing_revision_ref: {
          ...caseRecord.framing_revision_ref,
          manifest_profile_sha256: null,
        },
      },
      {
        ...caseRecord,
        comparison: {
          ...caseRecord.comparison,
          selected: { ...caseRecord.comparison.selected, values: [[66, 30]] },
        },
      },
      {
        ...caseRecord,
        comparison: {
          ...caseRecord.comparison,
          limits: ["no_completion_forecast"],
        },
      },
      {
        ...caseRecord,
        comparison: {
          ...caseRecord.comparison,
          limits: caseRecord.comparison.limits.filter(
            (limit) => limit !== "snapshot_derivation_not_established",
          ),
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          unexpected_authority: "verified",
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          mode: "verified_source",
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          mode: "assumptions_only",
          measured_input_count: 1,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          mode: "author_assignment",
          measured_input_count: 0,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          mode: "declared_inputs_matched",
          measured_input_count: 0,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          measured_input_count: 25,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          measured_input_count: 0,
          assumed_input_count: 0,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          measured_input_count: 1.5,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          measured_input_count: true,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          assumed_input_count: -1,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          assumed_input_count: 1.5,
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          source_currentness: "current",
        },
      },
      {
        ...caseRecord,
        measurement_basis: {
          ...caseRecord.measurement_basis,
          equation_derivation: "recomputed",
        },
      },
      { ...caseRecord, unintended_authority: true },
    ];
    for (const invalid of invalidCases) {
      expect(() =>
        narrowCapturedRunPaper(
          "run-1",
          { ...packet, case_record: invalid },
          bytes,
        ),
      ).toThrow(/contract_error.*capacity candidate/iu);
    }
    expect(() =>
      narrowCapturedRunPaper("run-1", { ...packet, artifact_links: [] }, bytes),
    ).toThrow(/bound artifact requirements are invalid/iu);
  });

  it.each(["author_assignment", "declared_inputs_matched"] as const)(
    "accepts a mixed $0 measurement basis through the Runtime API client",
    async (mode) => {
      const packet = candidateCapacityPacketFixture();
      const caseRecord = packet.case_record;
      if (caseRecord.availability !== "candidate_capacity") {
        throw new Error("Fixture must carry the candidate capacity case arm");
      }
      const measurementBasis = {
        mode,
        measured_input_count: 1,
        assumed_input_count: 1,
        equation_derivation: "not_established",
        source_currentness: "not_established",
      } as const;
      Object.assign(caseRecord, { measurement_basis: measurementBasis });
      const wire = `${JSON.stringify(packet)}\n`;
      const requests: Request[] = [];
      const fetchImpl = vi.fn(async (request: Request) => {
        requests.push(request);
        return new Response(wire, {
          headers: { "content-type": "application/json" },
          status: 200,
        });
      });

      const result = await fetchRunPaper("run-1", "", fetchImpl);

      expect(requests).toHaveLength(1);
      expect(
        (result.packet.case_record as unknown as Record<string, unknown>)
          .measurement_basis,
      ).toEqual(measurementBasis);
      expect(new TextDecoder().decode(result.rawPacketBytes)).toBe(wire);
    },
  );

  // expectTypeOf is compile-only and is not counted by vitest/expect-expect.
  // eslint-disable-next-line vitest/expect-expect
  it("exposes the run paper DesignRecord binding as the exact owner alias", () => {
    expectTypeOf<RunPaperDesignRecordBinding>().toEqualTypeOf<
      components["schemas"]["RunBoundDesignRecordBinding"]
    >();
  });

  it("forwards the raw replay multiset and captures the exact one response", async () => {
    const packet = runPaperPacketFixture();
    const wire = `  ${JSON.stringify(packet)}\n`;
    const requests: Request[] = [];
    const rawSearch =
      "?manifest_artifact_id=stale&manifest_artifact_id=current&paper_projection_hash=x";
    const fetchImpl = vi.fn(async (request: Request) => {
      requests.push(request);
      return new Response(wire, {
        headers: { "content-type": "application/json" },
        status: 200,
      });
    });

    const result = await fetchRunPaper("run-1", rawSearch, fetchImpl);

    expect(requests).toHaveLength(1);
    expect(new URL(requests[0].url).search).toBe(rawSearch);
    expect(new TextDecoder().decode(result.rawPacketBytes)).toBe(wire);
    expect(result.packet).toEqual(packet);
  });

  it("fails closed on missing bytes or the wrong frozen packet union", () => {
    const packet = runPaperPacketFixture();
    expect(() => narrowCapturedRunPaper("run-1", packet, null)).toThrow(
      /response bytes were not captured/iu,
    );
    expect(() =>
      narrowCapturedRunPaper(
        "run-1",
        { ...packet, packet_schema_version: "future" } as never,
        new Uint8Array([1]),
      ),
    ).toThrow(/contract_error.*packet version/iu);
    expect(() =>
      narrowCapturedRunPaper(
        "run-1",
        {
          ...packet,
          case_record: { availability: "empty" },
        } as never,
        new Uint8Array([1]),
      ),
    ).toThrow(/contract_error.*case/iu);
    expect(() =>
      narrowCapturedRunPaper(
        "run-2",
        packet,
        new TextEncoder().encode(JSON.stringify(packet)),
      ),
    ).toThrow(/contract_error.*requested run/iu);
    for (const mayNotUseFor of [[], ["case_identity"], ["placeholder"]]) {
      expect(() =>
        narrowCapturedRunPaper(
          "run-1",
          {
            ...packet,
            case_record: {
              ...packet.case_record,
              may_not_use_for: mayNotUseFor,
            },
          },
          new Uint8Array([1]),
        ),
      ).toThrow(/contract_error.*unavailable case/iu);
    }
  });

  it("admits the exact authority-abstaining arm with its bound record artifacts", () => {
    const packet = authorityAbstainingRunPaperPacketFixture();
    const rawPacketBytes = new TextEncoder().encode(JSON.stringify(packet));

    const captured = narrowCapturedRunPaper("run-1", packet, rawPacketBytes);

    expect(captured.packet.case_record.availability).toBe(
      "record_available_authority_abstaining",
    );
    expect(captured.packet.artifact_links).toHaveLength(2);
  });

  it("preserves selected profiles in run-paper links and refuses profile drift", () => {
    const packet = runPaperPacketFixture();
    const selectedProfile = `sha256:${"f".repeat(64)}`;
    const otherProfile = `sha256:${"e".repeat(64)}`;
    const link = packet.artifact_links[0];
    if (!link) {
      throw new Error("Fixture must carry an artifact link");
    }
    link.artifact_ref.manifest_profile_sha256 = selectedProfile;
    link.href = `/api/v1/artifacts/${link.artifact_ref.artifact_id}?${new URLSearchParams(
      { manifest_profile_sha256: selectedProfile },
    ).toString()}`;

    const captured = narrowCapturedRunPaper(
      "run-1",
      packet,
      new Uint8Array([1]),
    );
    expect(captured.packet.artifact_links[0]?.artifact_ref).toMatchObject({
      manifest_profile_sha256: selectedProfile,
    });

    link.href = `/api/v1/artifacts/${link.artifact_ref.artifact_id}`;
    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/artifact link is unbound/iu);

    link.href = `/api/v1/artifacts/${link.artifact_ref.artifact_id}?${new URLSearchParams(
      { manifest_profile_sha256: otherProfile },
    ).toString()}`;
    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/artifact link is unbound/iu);

    link.href = `/api/v1/artifacts/${link.artifact_ref.artifact_id}?${new URLSearchParams(
      { manifest_profile_sha256: selectedProfile },
    ).toString()}`;
    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).not.toThrow();

    link.artifact_ref.manifest_profile_sha256 = "not-a-profile";
    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/artifact link is unbound/iu);
  });

  it("binds run-paper case artifacts by profile as well as content ID", () => {
    const packet = JSON.parse(
      JSON.stringify(authorityAbstainingRunPaperPacketFixture()),
    ) as ReturnType<typeof authorityAbstainingRunPaperPacketFixture>;
    if (
      packet.case_record.availability !==
      "record_available_authority_abstaining"
    ) {
      throw new Error("Fixture must carry the authority-abstaining case arm");
    }
    const selectedProfile = `sha256:${"a".repeat(64)}`;
    const otherProfile = `sha256:${"b".repeat(64)}`;
    packet.case_record.design_record_binding.design_record_ref.manifest_profile_sha256 =
      selectedProfile;
    packet.case_record.design_record_binding.search_ledger_ref.manifest_profile_sha256 =
      selectedProfile;
    for (const link of packet.artifact_links) {
      link.artifact_ref.manifest_profile_sha256 = selectedProfile;
      link.href = `/api/v1/artifacts/${link.artifact_ref.artifact_id}?${new URLSearchParams(
        { manifest_profile_sha256: selectedProfile },
      ).toString()}`;
    }

    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).not.toThrow();

    const firstLink = packet.artifact_links[0];
    if (!firstLink) {
      throw new Error("Fixture must carry bound case artifact links");
    }
    packet.artifact_links[0] = {
      ...firstLink,
      artifact_ref: {
        ...firstLink.artifact_ref,
        manifest_profile_sha256: otherProfile,
      },
      href: `/api/v1/artifacts/${firstLink.artifact_ref.artifact_id}?${new URLSearchParams(
        { manifest_profile_sha256: otherProfile },
      ).toString()}`,
    };
    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/bound artifact requirements are invalid/iu);
  });

  it("rejects valid-looking nonreceipt values assigned to the wrong authority role", () => {
    const mutations = [
      (packet: ReturnType<typeof authorityAbstainingRunPaperPacketFixture>) => {
        if (
          packet.case_record.availability !==
          "record_available_authority_abstaining"
        ) {
          throw new Error(
            "Fixture must carry the authority-abstaining case arm",
          );
        }
        packet.case_record.grounding_nonreceipt.missing_authority =
          "hypothesis_ledger_admission_authority";
      },
      (packet: ReturnType<typeof authorityAbstainingRunPaperPacketFixture>) => {
        if (
          packet.case_record.availability !==
          "record_available_authority_abstaining"
        ) {
          throw new Error(
            "Fixture must carry the authority-abstaining case arm",
          );
        }
        packet.case_record.grounding_nonreceipt.owner_route =
          "polisyos.runtime.quality.hypothesis_ledger.HypothesisAdmissionState";
      },
      (packet: ReturnType<typeof authorityAbstainingRunPaperPacketFixture>) => {
        if (
          packet.case_record.availability !==
          "record_available_authority_abstaining"
        ) {
          throw new Error(
            "Fixture must carry the authority-abstaining case arm",
          );
        }
        packet.case_record.grounding_nonreceipt.denied_uses = [
          "admission_state",
          "admitted_case_projection",
          "available_run_paper_case",
        ];
      },
    ] as const;

    for (const mutate of mutations) {
      const packet = authorityAbstainingRunPaperPacketFixture();
      mutate(packet);
      expect(() =>
        narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
      ).toThrow(/contract_error.*authority nonreceipt/iu);
    }
  });

  it("rejects a record digest that is not bound to its observed artifact ref", () => {
    const packet = authorityAbstainingRunPaperPacketFixture();
    if (
      packet.case_record.availability !==
      "record_available_authority_abstaining"
    ) {
      throw new Error("Fixture must carry the authority-abstaining case arm");
    }
    packet.case_record.design_record_binding.design_record_content_digest = `sha256:${"8".repeat(64)}`;

    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/contract_error.*case binding/iu);
  });

  it("rejects a design record identity that differs from its run binding", () => {
    const packet = authorityAbstainingRunPaperPacketFixture();
    if (
      packet.case_record.availability !==
      "record_available_authority_abstaining"
    ) {
      throw new Error("Fixture must carry the authority-abstaining case arm");
    }
    packet.case_record.design_record.record_id = "case.design.substituted";

    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/contract_error.*case binding/iu);
  });

  it("rejects an abstaining packet without every bound record artifact link", () => {
    const packet = authorityAbstainingRunPaperPacketFixture();
    packet.artifact_links = packet.artifact_links.slice(1);

    expect(() =>
      narrowCapturedRunPaper("run-1", packet, new Uint8Array([1])),
    ).toThrow(/contract_error.*artifact requirements/iu);
  });

  it("uses a replay-complete key and never retains authority", async () => {
    const packet = runPaperPacketFixture();
    const rawPacketBytes = new TextEncoder().encode(JSON.stringify(packet));
    const getRunPaper = vi.fn().mockResolvedValue({ packet, rawPacketBytes });
    const rawSearch = "?paper_projection_hash=sha256%3Aabc";
    const query = runPaperQueryOptions({ getRunPaper }, "run-1", rawSearch);

    await expect(query.queryFn()).resolves.toEqual({ packet, rawPacketBytes });
    expect(query.queryKey).toEqual(queryKeys.runPaper("run-1", rawSearch));
    expect(runPaperQueryPolicy()).toEqual({ kind: "never_cache_authority" });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useRunPaper("run-1", rawSearch, { getRunPaper }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(getRunPaper).toHaveBeenCalledTimes(2);
  });

  it("does not request a Run Paper basis until the selected run is resolved", async () => {
    const packet = runPaperPacketFixture();
    const rawPacketBytes = new TextEncoder().encode(JSON.stringify(packet));
    const getRunPaper = vi.fn().mockResolvedValue({ packet, rawPacketBytes });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result, rerender } = renderHook(
      ({ enabled }) => useRunPaper("run-1", "", { getRunPaper }, enabled),
      { initialProps: { enabled: false }, wrapper },
    );

    expect(result.current.isPending).toBe(true);
    expect(getRunPaper).not.toHaveBeenCalled();

    rerender({ enabled: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(getRunPaper).toHaveBeenCalledOnce();
  });
});
