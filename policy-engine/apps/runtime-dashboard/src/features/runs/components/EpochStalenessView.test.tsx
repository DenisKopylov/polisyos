import type { ComponentType } from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import type { AdmittedEpochStalenessProjection } from "@/features/runs/domain/epochStaleness";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { TimeSemanticsLabel } from "@/shared/ui/temporal/TimeSemanticsLabel";
import { evidenceArtifactRefKey } from "@/shared/lib/domain/evidence";
import {
  EPOCH_PERTURBATION_CLASSES,
  epochProjection,
  epochStalenessAbsenceFixture,
  epochStalenessPositiveFixture,
  epochStalenessSixClassFixture,
} from "@/test/fixtures/epochStaleness";

import { EpochStalenessView } from "./EpochStalenessView";

function projection(candidate: Record<string, unknown>) {
  return epochProjection(
    candidate,
  ) as unknown as AdmittedEpochStalenessProjection;
}

describe("epoch staleness surface", () => {
  it("changes chrome when the underlying epoch state changes under one shell", () => {
    const Label = TimeSemanticsLabel as ComponentType<{
      epochSemantics: Record<string, unknown>;
    }>;
    const { rerender } = render(
      <Label
        epochSemantics={{
          asOf: "2026-02-11T12:00:00Z",
          asOfReason: null,
          currentEpochRef: `sha256:${"a".repeat(64)}`,
          epochRefs: [`sha256:${"a".repeat(64)}`],
          kind: "admitted",
          projectionSemanticHash: `sha256:${"b".repeat(64)}`,
          revalidationRequired: false,
          status: "current",
          validityStatus: "active",
        }}
      />,
    );

    expect(screen.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      "current",
    );
    expect(screen.getByTestId("time-semantics-as-of")).toHaveTextContent(
      "2026-02-11",
    );

    rerender(
      <Label
        epochSemantics={{
          asOf: "2026-02-12T12:00:00Z",
          asOfReason: null,
          currentEpochRef: `sha256:${"c".repeat(64)}`,
          epochRefs: [`sha256:${"a".repeat(64)}`, `sha256:${"c".repeat(64)}`],
          kind: "admitted",
          projectionSemanticHash: `sha256:${"d".repeat(64)}`,
          revalidationRequired: true,
          status: "revalidation_required",
          validityStatus: "review_required",
        }}
      />,
    );

    expect(screen.getByTestId("time-semantics-epoch-status")).toHaveTextContent(
      "revalidation required",
    );
    expect(screen.getByTestId("time-semantics-revalidation")).toHaveTextContent(
      "required",
    );
  });

  it("renders institutional and engineering absences as different usable states", () => {
    render(
      <EpochStalenessView
        projection={projection(epochStalenessAbsenceFixture())}
        rawBytes={new TextEncoder().encode('{"exact":"wire"}\n')}
      />,
    );

    const view = screen.getByTestId("epoch-staleness-view");
    expect(within(view).getAllByText("Authority not appointed")).toHaveLength(
      2,
    );
    expect(
      within(view).getByText("Engineering capability not wired"),
    ).toBeInTheDocument();
    expect(
      within(view).getByText("polisyos.runtime.quality.derived_observations"),
    ).toBeInTheDocument();
    expect(
      within(view).getByRole("button", {
        name: "Download run validity report (JSON)",
      }),
    ).toBeEnabled();
    expect(within(view).getByText(/Replay inspection/u)).toBeInTheDocument();
    expect(
      within(view).queryByText(/appoint signer|bypass/u),
    ).not.toBeInTheDocument();
  });

  it("renders six distinct causes and keeps appeal instance-scoped", () => {
    render(
      <EpochStalenessView
        projection={projection(epochStalenessSixClassFixture())}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );

    for (const sourceClass of EPOCH_PERTURBATION_CLASSES) {
      expect(
        screen.getByTestId(`epoch-perturbation-${sourceClass}`),
      ).toBeInTheDocument();
    }
    expect(screen.getByTestId("epoch-perturbation-appeal")).toHaveTextContent(
      /instance/u,
    );
    expect(
      screen.getByTestId("epoch-perturbation-correction"),
    ).toHaveTextContent(/dependency descendants/u);
  });

  it.each([
    ["en", "Replay inspection", "review required", "Semantic basis change"],
    [
      "uk",
      "Перегляд відтворення",
      "потрібен перегляд",
      "Зміна семантичної основи",
    ],
  ])(
    "shows the native semantic basis change in %s",
    async (locale, replayLabel, reviewLabel, sourceLabel) => {
      const candidate = epochStalenessAbsenceFixture();
      epochProjection(candidate).dependencies = [
        {
          source_ref: {
            artifact_id: `sha256:${"1".repeat(64)}`,
            kind: "epoch.semantic_manifest",
            media_type: "application/vnd.polisyos.epoch+json",
          },
          target_ref: {
            artifact_id: `sha256:${"2".repeat(64)}`,
            kind: "scientist.decision_packet",
            media_type: "application/json",
          },
          relation: "invalidates_issuance_basis",
          authority_purpose: "decision_validity_epoch_transition",
          disposition: "review_required",
          source_classes: ["semantic_basis_change"],
          advisory_event_refs: [
            {
              artifact_id: `sha256:${"3".repeat(64)}`,
              kind: "polisyos.epoch.native_semantic_basis_change_event",
              media_type: "application/json",
              manifest_profile_sha256: `sha256:${"4".repeat(64)}`,
            },
          ],
          owner_evidence_refs: [],
          recompute: {
            status: "not_established",
            predicate_provenance: "not_established",
            evidence_ref: null,
            evidence_content_hash: null,
          },
        },
      ];
      const previous = window.localStorage.getItem(LOCALE_STORAGE_KEY);
      const previousLang = document.documentElement.lang;
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      try {
        render(
          <LocaleProvider>
            <EpochStalenessView
              projection={projection(candidate)}
              rawBytes={new TextEncoder().encode("{}")}
            />
          </LocaleProvider>,
        );

        await userEvent.click(screen.getByText(replayLabel));
        const dependency = screen.getByText(/invalidates_issuance_basis/u);
        expect(dependency).toHaveTextContent(reviewLabel);
        expect(within(dependency).getByText(sourceLabel)).toBeVisible();
      } finally {
        document.documentElement.lang = previousLang;
        if (previous === null) {
          window.localStorage.removeItem(LOCALE_STORAGE_KEY);
        } else {
          window.localStorage.setItem(LOCALE_STORAGE_KEY, previous);
        }
      }
    },
  );

  it("renders replay boundaries instead of blending predecessor and successor epochs", () => {
    const candidate = epochStalenessAbsenceFixture();
    epochProjection(candidate).lineage = [
      {
        current_epoch_ref: `sha256:${"2".repeat(64)}`,
        predecessor_packet_ref: null,
        previous_epoch_ref: `sha256:${"1".repeat(64)}`,
        successor_packet_ref: null,
        transition_ref: null,
        trigger_event_refs: [],
      },
    ];
    render(
      <EpochStalenessView
        projection={projection(candidate)}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );

    const boundary = screen.getByTestId("epoch-boundary");
    expect(boundary).toHaveTextContent(`sha256:${"1".repeat(64)}`);
    expect(boundary).toHaveTextContent(`sha256:${"2".repeat(64)}`);
    expect(boundary).toHaveTextContent(/boundary/u);
  });

  it("changes stale certificate treatment when the owner state changes", () => {
    const candidate = epochStalenessAbsenceFixture();
    const certificateId = `sha256:${"7".repeat(64)}`;
    epochProjection(candidate).certificates = [
      {
        authority_purpose: "decision_validity",
        bound_epoch_ref: `sha256:${"1".repeat(64)}`,
        certificate_ref: {
          artifact_id: certificateId,
          kind: "runtime.epoch_certificate",
          media_type: "application/json",
        },
        current_epoch_ref: `sha256:${"2".repeat(64)}`,
        input_certificate_refs: [],
        native_coordinate_refs: [],
        recipe_ref: {
          artifact_id: `sha256:${"8".repeat(64)}`,
          kind: "runtime.derivation_recipe",
          media_type: "application/json",
        },
        revalidation_requirements: ["recompute owner evidence"],
        rule_schema_profile_refs: [],
        stale_reasons: ["input revision changed"],
        status: "stale",
        trigger_event_refs: [],
      },
    ];
    const { rerender } = render(
      <EpochStalenessView
        projection={projection(candidate)}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );
    const certificate = screen.getByTestId(
      `epoch-certificate-${encodeURIComponent(
        JSON.stringify([
          certificateId,
          "runtime.epoch_certificate",
          "application/json",
          null,
        ]),
      )}`,
    );
    expect(certificate).toHaveAttribute("data-certificate-status", "stale");
    expect(certificate).toHaveClass("line-through");

    const current = structuredClone(candidate);
    const currentProjection = epochProjection(current);
    currentProjection.certificates = [
      {
        ...(
          currentProjection.certificates as Array<Record<string, unknown>>
        )[0],
        bound_epoch_ref: `sha256:${"2".repeat(64)}`,
        revalidation_requirements: [],
        stale_reasons: [],
        status: "current",
      },
    ];
    rerender(
      <EpochStalenessView
        projection={projection(current)}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );
    expect(certificate).toHaveAttribute("data-certificate-status", "current");
    expect(certificate).not.toHaveClass("line-through");
  });

  it("renders same-content certificates with different profiles as distinct rows", () => {
    const candidate = epochStalenessAbsenceFixture();
    const artifactId = `sha256:${"7".repeat(64)}`;
    const firstProfile = `sha256:${"a".repeat(64)}`;
    const secondProfile = `sha256:${"b".repeat(64)}`;
    const certificate = (profile: string) => ({
      authority_purpose: "decision_validity",
      bound_epoch_ref: `sha256:${"1".repeat(64)}`,
      certificate_ref: {
        artifact_id: artifactId,
        kind: "runtime.epoch_certificate",
        media_type: "application/json",
        manifest_profile_sha256: profile,
      },
      current_epoch_ref: `sha256:${"2".repeat(64)}`,
      input_certificate_refs: [],
      native_coordinate_refs: [],
      recipe_ref: {
        artifact_id: `sha256:${"8".repeat(64)}`,
        kind: "runtime.derivation_recipe",
        media_type: "application/json",
      },
      revalidation_requirements: ["recompute owner evidence"],
      rule_schema_profile_refs: [],
      stale_reasons: ["input revision changed"],
      status: "stale",
      trigger_event_refs: [],
    });
    const certificates = [
      certificate(firstProfile),
      certificate(secondProfile),
    ];
    epochProjection(candidate).certificates = certificates;

    render(
      <EpochStalenessView
        projection={projection(candidate)}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );

    for (const profile of [firstProfile, secondProfile]) {
      const ref = {
        artifact_id: artifactId,
        kind: "runtime.epoch_certificate",
        media_type: "application/json",
        manifest_profile_sha256: profile,
      };
      expect(
        screen.getByTestId(
          `epoch-certificate-${encodeURIComponent(evidenceArtifactRefKey(ref))}`,
        ),
      ).toBeInTheDocument();
    }
    expect(screen.getAllByTestId(/^epoch-certificate-/u)).toHaveLength(2);
  });

  it("renders and releases the OpenWorldRisk freeze from owner state", () => {
    const absence = epochStalenessAbsenceFixture();
    const { rerender } = render(
      <EpochStalenessView
        projection={projection(absence)}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );
    expect(screen.getByTestId("epoch-open-world-freeze")).toBeInTheDocument();

    rerender(
      <EpochStalenessView
        projection={projection(epochStalenessPositiveFixture())}
        rawBytes={new TextEncoder().encode("{}")}
      />,
    );
    expect(
      screen.queryByTestId("epoch-open-world-freeze"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("epoch-fixture-only")).toHaveTextContent(
      "Fixture-only evidence",
    );
    expect(screen.getByTestId("epoch-fixture-only")).toHaveTextContent(
      "never production authority",
    );
  });
});
