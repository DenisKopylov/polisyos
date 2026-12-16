import { useEffect, useState } from "react";

import {
  epochNonreceipt,
  TimeSemanticsLabel,
} from "@/shared/ui/temporal/TimeSemanticsLabel";

import { AccessibilityEvidence } from "../components/AccessibilityEvidence";
import { ClaimPostureRegister } from "../components/ClaimPostureRegister";
import { PostureMethodology } from "../components/PostureMethodology";
import { useTrustCopy } from "../copy/useTrustCopy";
import { loadPosture, type PostureLoadResult } from "../domain/loadPosture";
import type { ClaimPostureAudience } from "../domain/posture";
import { downloadTrustPostureMachine } from "../export/trustPostureTwin";

type HumanAudience = Exclude<ClaimPostureAudience, "MACHINE">;
const HUMAN_AUDIENCES: readonly HumanAudience[] = ["PUBLIC", "REVIEWER"];

/** Public, artifact-backed trust posture route. */
export default function TrustPosturePage() {
  const { tTrust } = useTrustCopy();
  const [audience, setAudience] = useState<HumanAudience>("PUBLIC");
  const [result, setResult] = useState<PostureLoadResult | null>(null);
  const epochSemantics = epochNonreceipt();

  useEffect(() => {
    let current = true;
    void loadPosture().then((loaded) => {
      if (current) setResult(loaded);
    });
    return () => {
      current = false;
    };
  }, []);

  return (
    <div
      className="min-h-screen bg-[var(--canvas)] px-4 py-8 text-[var(--ink)] sm:px-8"
      data-testid="trust-posture-page"
    >
      <div className="mx-auto max-w-6xl">
        <header className="rounded-[var(--radius-lg)] border border-[var(--line)] bg-[var(--paper)] p-6">
          <p className="text-xs font-semibold tracking-[0.2em] text-[var(--slate)] uppercase">
            {tTrust("eyebrow")}
          </p>
          <h1 className="mt-2 text-3xl font-extrabold tracking-tight">
            {tTrust("title")}
          </h1>
          <p className="mt-3 max-w-3xl text-sm text-[var(--slate)]">
            {tTrust("pageFrame")}
          </p>
        </header>

        {result === null ? (
          <p className="mt-6" aria-live="polite" role="status">
            {tTrust("loading")}
          </p>
        ) : null}

        {result?.status === "unavailable" ? (
          <section
            className="mt-6 rounded-[var(--radius-lg)] border border-[var(--line)] bg-[var(--paper)] p-6"
            data-testid="trust-posture-unavailable"
            role="status"
          >
            <h2 className="text-xl font-bold">{tTrust("unavailableTitle")}</h2>
            <p className="mt-2 text-sm text-[var(--slate)]">
              {tTrust("unavailableFrame")}
            </p>
          </section>
        ) : null}

        {result?.status === "available" ? (
          <div className="mt-6 space-y-6">
            <div className="flex flex-wrap items-end justify-between gap-4 rounded-[var(--radius-lg)] border border-[var(--line)] bg-[var(--paper)] p-4">
              <div
                aria-label={tTrust("detailControlLabel")}
                className="flex flex-wrap gap-2"
                role="group"
              >
                {HUMAN_AUDIENCES.map((value) => (
                  <button
                    key={value}
                    type="button"
                    aria-pressed={audience === value}
                    className="rounded-[var(--radius-pill)] border border-[var(--line)] px-3 py-2 text-sm font-semibold"
                    onClick={() => setAudience(value)}
                  >
                    {value === "PUBLIC"
                      ? tTrust("publicSummary")
                      : tTrust("reviewerDetails")}
                  </button>
                ))}
              </div>
              <button
                type="button"
                className="rounded-[var(--radius-pill)] border border-[var(--line)] px-3 py-2 text-sm font-semibold"
                onClick={() => downloadTrustPostureMachine(result.rawBytes)}
              >
                {tTrust("downloadMachine")}
              </button>
            </div>

            <TimeSemanticsLabel
              epochSemantics={epochSemantics}
              payloadAsOf={result.register.register_as_of}
              payloadTimeRole="register_snapshot"
            >
              <div data-testid="trust-basis-currentness">
                <dt className="font-semibold">{tTrust("currentnessLabel")}</dt>
                <dd>
                  {tTrust("basisCurrentnessUnknown")}
                  <details className="mt-1" open>
                    <summary className="cursor-pointer">
                      {tTrust("technicalDetailsLabel")}
                    </summary>
                    <p className="mt-1 font-mono">
                      {tTrust("timeReasonCodeLabel")}:{" "}
                      <code>
                        {epochSemantics.asOfReason ?? tTrust("notEstablished")}
                      </code>
                    </p>
                  </details>
                </dd>
              </div>
            </TimeSemanticsLabel>
            <ClaimPostureRegister
              audience={audience}
              register={result.register}
            />
            <PostureMethodology
              audience={audience}
              register={result.register}
            />
            <AccessibilityEvidence register={result.register} />
          </div>
        ) : null}
      </div>
    </div>
  );
}
