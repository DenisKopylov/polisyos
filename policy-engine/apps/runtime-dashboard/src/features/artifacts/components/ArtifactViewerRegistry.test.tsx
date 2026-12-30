import type { ReactNode } from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const { labelMock, tMock } = vi.hoisted(() => ({
  labelMock: vi.fn(
    (_mapName: string, value: string | null | undefined, fallback?: string) =>
      value ? `label:${value}` : (fallback ?? "-"),
  ),
  tMock: vi.fn((path: string, vars?: Record<string, unknown>) =>
    vars ? `${path}:${JSON.stringify(vars)}` : path,
  ),
}));

vi.mock("@/shared/i18n/LocaleProvider", async () => {
  const actual = await vi.importActual<
    typeof import("@/shared/i18n/LocaleProvider")
  >("@/shared/i18n/LocaleProvider");
  return {
    ...actual,
    useI18n: () => ({
      label: labelMock,
      t: tMock,
    }),
  };
});

vi.mock("@polisyos/atlas-ui", async () => {
  const actual =
    await vi.importActual<typeof import("@polisyos/atlas-ui")>(
      "@polisyos/atlas-ui",
    );
  return {
    ...actual,
    Badge: ({ children, kind }: { children: ReactNode; kind: string }) => (
      <span data-kind={kind}>{children}</span>
    ),
    JsonPreview: ({ data }: { data: unknown }) => (
      <pre data-testid="json-preview">{JSON.stringify(data)}</pre>
    ),
  };
});

vi.mock("@/features/artifacts/components/DecisionCardView", () => ({
  default: ({
    artifactKind,
    payload,
  }: {
    artifactKind: string;
    payload: unknown;
  }) => (
    <div
      data-testid="decision-card-view"
      data-payload={JSON.stringify(payload)}
    >
      {artifactKind}
    </div>
  ),
}));

vi.mock(
  "@/features/artifacts/components/simulation/SimulationResultsViewer",
  () => ({
    default: ({ artifactKind }: { artifactKind: string }) => (
      <div data-testid="simulation-results-viewer">{artifactKind}</div>
    ),
  }),
);

vi.mock("@/features/artifacts/components/trinity/TrinityCard", () => ({
  default: () => <div data-testid="trinity-card-view">trinity</div>,
}));

import {
  getArtifactViewerDescriptor,
  renderArtifactViewer,
} from "@/features/artifacts/components/ArtifactViewerRegistry";
import { parseEvidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import { EpochSemanticsProvider } from "@/shared/ui/temporal/TimeSemanticsLabel";

function renderViewer(kind: string, preview: unknown) {
  return render(
    <MemoryRouter>{renderArtifactViewer({ kind, preview })}</MemoryRouter>,
  );
}

describe("ArtifactViewerRegistry", () => {
  beforeEach(() => {
    labelMock.mockClear();
    tMock.mockClear();
  });

  it("extracts deduped related artifact refs from nested preview shapes", () => {
    const descriptor = getArtifactViewerDescriptor({
      kind: "scientist.preflight_report",
      preview: {
        artifacts: {
          plan: "artifact-3",
        },
        decision_packet_ref: {
          artifact_id: "artifact-1",
          manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
        },
        inputs: {
          bundle: {
            artifact_id: "artifact-4",
          },
          inline: "artifact-5",
        },
        links: {
          duplicate: {
            artifact_id: "artifact-1",
            manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
          },
          report: {
            artifact_id: "artifact-1",
            manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
          },
          malformed: {
            artifact_id: "artifact-1",
            manifest_profile_sha256: "sha256:not-a-profile",
          },
        },
      },
    });

    expect(descriptor.title).toBe("scientist.preflight_report");
    expect(descriptor.relatedRefs.map((ref) => ref.artifactId)).toEqual([
      "artifact-3",
      "artifact-1",
      "artifact-4",
      "artifact-5",
      "artifact-1",
    ]);
    expect(
      descriptor.relatedRefs
        .filter((ref) => ref.artifactId === "artifact-1")
        .map((ref) => ref.artifactRef.manifest_profile_sha256),
    ).toEqual([`sha256:${"a".repeat(64)}`, `sha256:${"b".repeat(64)}`]);
  });

  it("keeps same-blob related manifest profiles separately navigable", () => {
    renderViewer("scientist.preflight_report", {
      decision_packet_ref: {
        artifact_id: "artifact-shared",
        manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
      },
      links: {
        sibling: {
          artifact_id: "artifact-shared",
          manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
        },
      },
    });

    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(2);
    const firstUrl = new URL(
      links[0]!.getAttribute("href")!,
      "http://localhost",
    );
    const secondUrl = new URL(
      links[1]!.getAttribute("href")!,
      "http://localhost",
    );
    const selectedRefs = [firstUrl, secondUrl].map((url) =>
      parseEvidenceArtifactRefKey(url.searchParams.get("artifactRefKey") ?? ""),
    );
    expect(firstUrl.pathname).toBe("/artifacts/artifact-shared");
    expect(secondUrl.pathname).toBe("/artifacts/artifact-shared");
    expect(firstUrl.searchParams.get("tab")).toBe("content");
    expect(secondUrl.searchParams.get("tab")).toBe("content");
    expect(selectedRefs).toEqual([
      {
        artifact_id: "artifact-shared",
        kind: null,
        media_type: null,
        manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
      },
      {
        artifact_id: "artifact-shared",
        kind: null,
        media_type: null,
        manifest_profile_sha256: `sha256:${"b".repeat(64)}`,
      },
    ]);
  });

  it.each([
    ["lex.legal_report", { jurisdiction: "EU", status: "blocked" }],
    ["ir.causal_effect_report", { point_estimate: 1.2 }],
    ["scientist.evaluator_report", { score: 0.72 }],
    ["fabric.quality_report", { quality_score: 0.77 }],
  ])(
    "marks %s as temporally unestablished at the shared viewer boundary",
    (kind, preview) => {
      renderViewer(kind, preview);

      const timeSemantics = screen.getAllByTestId("time-semantics");
      expect(timeSemantics).toHaveLength(1);
      expect(timeSemantics[0]).toHaveAttribute(
        "data-epoch-presentation",
        "nonreceipt",
      );
      expect(timeSemantics[0]).toHaveAttribute(
        "data-epoch-status",
        "not_established",
      );
    },
  );

  it("marks the typed simulation viewer as temporally unestablished", async () => {
    renderViewer("foundry.simulation_result", { result: "ok" });

    expect(screen.getAllByTestId("time-semantics")).toHaveLength(1);
    expect(
      await screen.findByTestId("simulation-results-viewer"),
    ).toHaveTextContent("foundry.simulation_result");
  });

  it("does not borrow an unrelated admitted epoch for a typed summary", () => {
    const epochRef = `sha256:${"a".repeat(64)}`;
    render(
      <MemoryRouter>
        <EpochSemanticsProvider
          value={{
            asOf: "2026-12-30T12:00:00Z",
            asOfReason: null,
            currentEpochRef: epochRef,
            epochRefs: [epochRef],
            kind: "admitted",
            projectionSemanticHash: epochRef,
            revalidationRequired: false,
            status: "current",
            validityStatus: "valid",
          }}
        >
          {renderArtifactViewer({
            kind: "fabric.quality_report",
            preview: { quality_score: 0.77 },
          })}
        </EpochSemanticsProvider>
      </MemoryRouter>,
    );

    const timeSemantics = screen.getByTestId("time-semantics");
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-presentation",
      "nonreceipt",
    );
    expect(timeSemantics).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
    expect(screen.getByTestId("time-semantics-epoch")).not.toHaveTextContent(
      epochRef,
    );
  });

  it.each([
    "ir.causal_effect_report",
    "ir.discrete_distribution_summary",
    "scientist.evaluator_report",
  ])("leaves the epoch label to the manifest owner for %s", (kind) => {
    render(
      <MemoryRouter>
        {renderArtifactViewer({
          kind,
          preview: {},
          quantityTimePlacement: "manifest",
        })}
      </MemoryRouter>,
    );

    expect(screen.queryByTestId("time-semantics")).not.toBeInTheDocument();
  });

  it("refuses malformed typed metadata instead of degrading it to an ID-only link", () => {
    const descriptor = getArtifactViewerDescriptor({
      kind: "scientist.preflight_report",
      preview: {
        malformed_kind: {
          artifact_id: "artifact-invalid-kind",
          kind: 42,
          media_type: "application/json",
        },
        malformed_media_type: {
          artifact_id: "artifact-invalid-media",
          kind: "valid.kind",
          media_type: "   ",
        },
      },
    });

    expect(descriptor.relatedRefs).toEqual([]);
  });

  it("routes only the current card from a decision-grade export", async () => {
    const currentCard = {
      confidence: "HIGH",
      decision_authority_scope: "internal_export_assessment_only",
      decision_can_authorize_action: false,
      decision_status: "valid",
      decision_audience: "reviewer",
      decision_status_source: "payload.continuous_governance.status",
      decision_version_source:
        "payload.claim_current_head.head_generation+head_content_hash",
      decision_suitability: "admissible",
      decision_freshness: "current",
      decision_version: `generation=0 sha256:${"a".repeat(64)}`,
      decision_next_step: "Request review.",
      decision_warnings: [],
      issues: { blocker_count: 0, warning_count: 0 },
      source_hash: "573619947deafc03",
      decision_assessment_sha256:
        "sha256:7e5399c639ed33dd508cf977f733b8d04226aa26ae59742c7c1a668bb5f59bc4",
      run_id: "current-run",
      verdict: "APPROVE",
    };
    renderViewer("scientist.decision_grade_export", {
      current_card: currentCard,
      payload: {
        confidence: "LOW",
        decision_packet_ref: {
          artifact_id: "historical-run-ref",
          kind: "scientist.decision_packet",
          media_type: "application/json",
        },
        run_id: "historical-run",
        verdict: "REVIEW",
      },
    });

    const cardView = await screen.findByTestId("decision-card-view");
    expect(cardView).toHaveTextContent("scientist.decision_grade_export");
    expect(cardView).toHaveAttribute(
      "data-payload",
      JSON.stringify(currentCard),
    );
    expect(cardView.getAttribute("data-payload")).not.toContain(
      "historical-run",
    );
    expect(screen.getByTestId("json-preview")).toHaveTextContent(
      JSON.stringify(currentCard),
    );
    expect(screen.getByTestId("json-preview")).not.toHaveTextContent(
      "historical-run",
    );
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it.each(["empty", "blank", "promoted", "coherent", "substituted"])(
    "withholds the current card and raw preview on a lost or contradicted limitation (%s)",
    async (damage) => {
      const mixed = {
        confidence: "MEDIUM",
        decision_authority_scope: "internal_export_assessment_only",
        decision_can_authorize_action: false,
        decision_status: "valid",
        decision_audience: "reviewer",
        decision_status_source: "payload.continuous_governance.status",
        decision_version_source:
          "payload.claim_current_head.head_generation+head_content_hash",
        decision_suitability: "limited",
        decision_next_step: "Review the contested evidence.",
        decision_freshness: "current",
        decision_version: `generation=0 sha256:${"a".repeat(64)}`,
        decision_warnings: [
          "claim_ledger_export.claims[0].support_status=contested",
        ],
        issues: { blocker_count: 0, warning_count: 1 },
        key_metrics: [],
        policy_summary: "Evidence contested",
        run_id: "same-owner-run",
        source_hash: "f007bacb05d13199",
        decision_assessment_sha256:
          "sha256:213e394c0303d680e4faacb4357941d714259b8dab98dbc0af0fb17fef3aba10",
        verdict: "REVIEW",
      };
      const control = renderViewer("scientist.decision_grade_export", {
        current_card: mixed,
      });
      expect(await screen.findByTestId("decision-card-view")).toHaveAttribute(
        "data-payload",
        JSON.stringify(mixed),
      );
      control.unmount();
      const corrupted = {
        ...mixed,
        ...(damage === "coherent"
          ? {
              verdict: "APPROVE",
              decision_suitability: "admissible",
              decision_warnings: [],
              issues: { blocker_count: 0, warning_count: 0 },
            }
          : damage === "substituted"
            ? { decision_warnings: ["Reviewed"] }
            : damage === "promoted"
              ? { verdict: "APPROVE", decision_suitability: "admissible" }
              : { decision_warnings: damage === "empty" ? [] : [" "] }),
      };
      renderViewer("scientist.decision_grade_export", {
        current_card: corrupted,
        payload: { ...mixed, verdict: "APPROVE", run_id: "historical-only" },
      });
      expect(await screen.findByTestId("decision-card-view")).toHaveAttribute(
        "data-payload",
        "null",
      );
      expect(screen.getByTestId("json-preview")).toHaveTextContent("null");
      expect(
        screen.queryByText(/historical-only|Evidence contested/u),
      ).not.toBeInTheDocument();
    },
  );

  it("does not fall back to the historical export payload without a current card", async () => {
    renderViewer("scientist.decision_grade_export", {
      payload: {
        confidence: "HIGH",
        decision_packet_ref: {
          artifact_id: "historical-only-ref",
          kind: "scientist.decision_packet",
          media_type: "application/json",
        },
        run_id: "historical-only",
        verdict: "APPROVE",
      },
    });

    expect(await screen.findByTestId("decision-card-view")).toHaveAttribute(
      "data-payload",
      "null",
    );
    expect(screen.getByTestId("json-preview")).toHaveTextContent("null");
    expect(screen.getByTestId("json-preview")).not.toHaveTextContent(
      "historical-only",
    );
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("keeps malformed translator diagnostics out of the untyped JSON fallback", async () => {
    renderViewer("scientist.translator_compliance_diagnostic", {
      schema_version: "1.0",
      publication_status: "authorized",
      candidate_brief: { executive_summary: "unchecked candidate content" },
    });
    expect(
      await screen.findByTestId("translator-compliance-invalid"),
    ).toBeVisible();
    expect(
      screen.queryByText(/unchecked candidate content/u),
    ).not.toBeInTheDocument();
  });

  it("falls back to the raw JSON viewer for untyped artifact kinds", () => {
    renderViewer("custom.preview", { foo: "bar" });

    expect(screen.getByTestId("json-preview")).toHaveTextContent(
      '{"foo":"bar"}',
    );
    expect(screen.queryByText("pages.artifacts.title")).not.toBeInTheDocument();
  });

  it("routes metric-validation reports to the simulation viewer", async () => {
    renderViewer("scientist.metric_validation_report", {
      comparisons: [],
      family_adjustment: { method: "holm" },
    });

    expect(
      await screen.findByTestId("simulation-results-viewer"),
    ).toHaveTextContent("scientist.metric_validation_report");
  });

  it("renders the preflight report viewer with diagnostics, hints, notes, and related refs", () => {
    renderViewer("scientist.preflight_report", {
      decision_packet_ref: {
        artifact_id: "artifact-1",
      },
      diagnostics: [
        {
          code: "missing_data",
          message: "Missing source",
          replanning_hints: ["Pin dataset"],
          severity: "warning",
        },
      ],
      notes: ["Review license"],
      ready_to_run: false,
    });

    expect(screen.getByText("pages.artifacts.title")).toBeInTheDocument();
    const decisionPacketUrl = new URL(
      screen
        .getByRole("link", { name: "Decision Packet Ref" })
        .getAttribute("href")!,
      "http://localhost",
    );
    expect(decisionPacketUrl.pathname).toBe("/artifacts/artifact-1");
    expect(decisionPacketUrl.searchParams.get("tab")).toBe("content");
    expect(
      parseEvidenceArtifactRefKey(
        decisionPacketUrl.searchParams.get("artifactRefKey") ?? "",
      ),
    ).toEqual({
      artifact_id: "artifact-1",
      kind: null,
      media_type: null,
      manifest_profile_sha256: null,
    });
    expect(screen.getByText("missing_data")).toBeInTheDocument();
    expect(screen.getByText("Missing source")).toBeInTheDocument();
    expect(screen.getByText("label:warning")).toHaveAttribute(
      "data-kind",
      "neutral",
    );
    expect(
      screen.getByText('pages.artifacts.viewers.hints:{"hints":"Pin dataset"}'),
    ).toBeInTheDocument();
    expect(screen.getByText("- Review license")).toBeInTheDocument();
  });

  it("keeps all three preflight readiness facts in neutral owner-recorded clothing", () => {
    let view = renderViewer("scientist.preflight_report", {
      ready_to_run: true,
    });
    expect(screen.getByText("common.ready")).toHaveAttribute(
      "data-kind",
      "neutral",
    );

    view.unmount();
    view = renderViewer("scientist.preflight_report", {
      ready_to_run: false,
    });
    expect(screen.getByText("common.blocked")).toHaveAttribute(
      "data-kind",
      "neutral",
    );

    view.unmount();
    renderViewer("scientist.preflight_report", { diagnostics: [] });
    expect(screen.getByText("common.unavailable")).toHaveAttribute(
      "data-kind",
      "neutral",
    );
  });

  it("reports zero preflight diagnostics only when an empty list was received", () => {
    const reported = { ready_to_run: true, notes: ["Review complete"] };
    const view = renderViewer("scientist.preflight_report", {
      ...reported,
      diagnostics: [],
    });
    expect(screen.getAllByText("0")).toHaveLength(2);

    view.unmount();
    renderViewer("scientist.preflight_report", reported);
    expect(screen.queryByText("0")).not.toBeInTheDocument();
    expect(screen.getAllByText("common.unavailable")).toHaveLength(2);
  });

  it("renders evaluator and reproducibility typed viewers", () => {
    let view = renderViewer("scientist.evaluator_report", {
      diagnostics: [{ code: "guardrail", message: "Needs review" }],
      reasons: ["Policy breach"],
      replanning_hints: ["Try a different source"],
      scores: {
        budget_score: 0.1,
        kpi_score: 0.6,
        total_score: 0.4,
      },
      verdict: "APPROVE",
    });

    expect(screen.getByText("- Policy breach")).toBeInTheDocument();
    expect(screen.getByText("- Try a different source")).toBeInTheDocument();
    expect(screen.getByText("Needs review")).toBeInTheDocument();

    view.unmount();

    view = renderViewer("scientist.reproducibility_manifest", {
      data_snapshot_hash: "snapshot-1",
      determinism_tier: "strict",
      input_bindings_hash: "bindings-1",
      method_catalog_hash: "catalog-1",
      missing_refs: ["artifact-a"],
      plan_hash: "plan-1",
      readiness: "partial",
      registry_hash: "registry-1",
      seed: "1234",
      suggested_next_step: "Retry with pinned sources",
      why_partial: ["Missing snapshot"],
    });

    expect(screen.getByText("- Missing snapshot")).toBeInTheDocument();
    expect(screen.getByText("- artifact-a")).toBeInTheDocument();
    expect(screen.getByText("Retry with pinned sources")).toBeInTheDocument();
  });

  it("reports an unfamiliar legal result without interpreting it as authority", () => {
    renderViewer("lex.legal_report", { status: "new-registry-result" });
    expect(
      screen.getAllByText("pages.artifacts.viewers.reportedLegalStatus"),
    ).toHaveLength(2);
    expect(screen.getAllByText("new-registry-result")).toHaveLength(2);
    expect(screen.getByTestId("time-semantics")).toHaveAttribute(
      "data-epoch-status",
      "not_established",
    );
  });

  it("renders legal, quality, and causal viewers", () => {
    let view = renderViewer("lex.legal_report", {
      issues: [{ code: "legal-risk", message: "Needs legal review" }],
      jurisdiction: "EU",
      recommendations: ["Escalate to counsel"],
      status: "blocked",
    });

    expect(screen.getByText("legal-risk")).toBeInTheDocument();
    expect(screen.getByText("Needs legal review")).toBeInTheDocument();
    expect(screen.getByText("- Escalate to counsel")).toBeInTheDocument();

    view.unmount();

    view = renderViewer("fabric.quality_report", {
      gates: {
        status: "warn",
      },
      metrics: {
        completeness: 0.71,
        coverage: 0.82,
      },
      quality_score: 0.77,
      violations: ["coverage_gap"],
    });

    expect(
      screen.getByText("pages.artifacts.viewers.gateStatus"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.artifacts.viewers.coverageGaps"),
    ).toBeInTheDocument();
    expect(screen.getByText("completeness, coverage")).toBeInTheDocument();

    view.unmount();

    renderViewer("ir.causal_effect_report", {
      confidence_interval: [0.02, 0.04],
      confidence_level: 0.95,
      estimand: "ATT",
      inference_method: "bootstrap",
      method: "synthetic_control",
      n_control: 50,
      n_treated: 50,
      point_estimate: 0.0314,
      post_periods: 5,
      pre_periods: 5,
      sample_size: 100,
      schema_version: "1.1",
      standard_error: 0.004,
      status: "success",
      transport_result: {
        assumptions: ["Ignorability"],
        portability_blockers: ["Dataset mismatch"],
        status: "portable",
      },
    });

    expect(screen.getByText("- Ignorability")).toBeInTheDocument();
    expect(screen.getByText("- Dataset mismatch")).toBeInTheDocument();
    const causalPointQuantities = screen
      .getAllByTestId("quantity")
      .filter((quantity) =>
        [
          "artifact_summary_causal_effect_estimate",
          "artifact_causal_effect_estimate",
        ].includes(quantity.getAttribute("data-quantity-metric-id") ?? ""),
      );
    expect(causalPointQuantities).toHaveLength(2);
    for (const quantity of causalPointQuantities) {
      expect(quantity).toHaveTextContent("0.0314");
    }
  });

  it("withholds raw migration receipt previews when history is not available", () => {
    const rawMarker = "migration-receipt-raw-payload-must-not-render";
    renderViewer("runtime.migration_receipt", { raw: rawMarker });

    expect(screen.getByTestId("migration-history-unavailable")).toBeVisible();
    expect(screen.queryByTestId("json-preview")).not.toBeInTheDocument();
    expect(
      screen.queryByText(new RegExp(rawMarker, "u")),
    ).not.toBeInTheDocument();
  });

  it("renders mocked lazy viewers for decision, simulation, and trinity kinds", async () => {
    let view = renderViewer("scientist.decision_card", {
      title: "Decision",
    });
    expect(await screen.findByTestId("decision-card-view")).toHaveTextContent(
      "scientist.decision_card",
    );

    view.unmount();

    view = renderViewer("foundry.simulation_result", {
      result: "ok",
    });
    expect(
      await screen.findByTestId("simulation-results-viewer"),
    ).toHaveTextContent("foundry.simulation_result");

    view.unmount();

    renderViewer("ir.trinity_bundle", {
      summary: "bundle",
    });
    expect(await screen.findByTestId("trinity-card-view")).toHaveTextContent(
      "trinity",
    );
  });
});
