import type { RunPaperPacket } from "@/features/runs/api/useRunPaper";
import type { RunDeckSnapshot } from "@/features/runs/domain/compare";
import type { RunPaperStatusProjection } from "@/features/runs/domain/runPaperStatusProjection";
import { AtlasBrand } from "@/shared/brand/AtlasBrand";
import { Quantity } from "@/shared/ui/quantity";
import {
  TimeSemanticsLabel,
  type TimeSemanticsLabelProps,
} from "@/shared/ui/temporal/TimeSemanticsLabel";
import { Badge, Button } from "@polisyos/atlas-ui";

export type RunDeckTimeSemantics = Pick<
  TimeSemanticsLabelProps,
  "epochSemantics" | "payloadAsOf" | "txAt" | "validAt"
>;

export type AtlasRunDeckSlideId =
  | "cover"
  | "verdict"
  | "metrics"
  | "tradeoff"
  | "evidence"
  | "closing";

export type RunDeckSourceBasis = Readonly<
  | {
      mayAuthorize: false;
      projection: RunPaperStatusProjection;
      reportHref: string;
    }
  | {
      binding: Pick<
        NonNullable<RunPaperPacket["basis_binding"]>,
        "binding_status" | "claim_currentness" | "decision_validity_status"
      > | null;
      displayCandidateProjection: boolean;
      intendedAudiences: readonly string[] | null;
      mayAuthorize: false;
      projectionHash: string | null;
      projectionRuleVersion: string | null;
      reason: string;
      reportHref: string | null;
      runId: string;
      projection: null;
    }
>;

/** A missing projection cannot inherit a current label from an inconsistent packet. */
export function runDeckBasisLabel(
  basis: RunDeckSourceBasis,
): NonNullable<RunPaperPacket["basis_binding"]>["binding_status"] {
  return basis.projection ? "current" : "not_established";
}

export type AtlasRunDeckCopy = {
  blockerState: string;
  closingEyebrow: string;
  closingTitle: string;
  confidence: string;
  decisionContextEyebrow?: string;
  dependencies: string;
  evidenceEyebrow: string;
  exportSlide: string;
  metricsEyebrow: string;
  sourceBasisAudience: string;
  sourceBasisAuthority: string;
  sourceBasisHash: string;
  sourceBasisLimitation: string;
  sourceBasisNo: string;
  sourceBasisNotEstablished: string;
  sourceBasisReport: string;
  sourceBasisRule: string;
  sourceBasisStatus: string;
  sourceBasisCurrent: string;
  ownerDecision?: string;
  ownerDecisionEyebrow?: string;
  ownerDecisionTitle?: string;
  reviewContext?: string;
  supportingOwnerEvidence?: string;
  [presentationKey: string]: string | undefined;
};

export const DEFAULT_ATLAS_RUN_DECK_COPY: AtlasRunDeckCopy = {
  blockerState: "Blocker state",
  closingEyebrow: "Action window",
  closingTitle: "Next action and comment window",
  confidence: "Confidence",
  decisionContextEyebrow: "Decision context",
  dependencies: "Downstream dependencies",
  evidenceEyebrow: "Evidence and dissent",
  exportSlide: "Slide PNG",
  metricsEyebrow: "Real runtime metrics",
  sourceBasisAudience: "Intended audiences",
  sourceBasisAuthority: "May authorize",
  sourceBasisHash: "Run-paper projection hash",
  sourceBasisLimitation:
    "Descriptive candidate view only. It does not establish causal identification or publication authority.",
  sourceBasisNo: "No",
  sourceBasisNotEstablished: "not established",
  sourceBasisReport: "Open the exact run paper",
  sourceBasisRule: "Projection rule",
  sourceBasisStatus: "Basis status",
  sourceBasisCurrent: "current",
  ownerDecision: "Owner decision",
  ownerDecisionEyebrow: "Owner decision",
  ownerDecisionTitle: "Decision label supplied by the owner",
  reviewContext: "Review context",
  supportingOwnerEvidence: "Supporting owner evidence",
};

function DeckSlide({
  action,
  children,
  copy,
  eyebrow,
  id,
  sourceBasis,
  timeSemantics,
  title,
}: {
  action?: React.ReactNode;
  children: React.ReactNode;
  copy: AtlasRunDeckCopy;
  eyebrow: string;
  id: AtlasRunDeckSlideId;
  sourceBasis?: RunDeckSourceBasis;
  timeSemantics?: RunDeckTimeSemantics;
  title: string;
}) {
  const stamp = sourceBasis?.projection ? sourceBasis.projection : sourceBasis;
  const projectionHash = stamp?.projectionHash ?? null;
  const projectionRuleVersion = stamp?.projectionRuleVersion ?? null;
  const intendedAudiences = stamp?.intendedAudiences ?? null;
  return (
    <section
      className="atlas-deck-slide"
      data-testid={`run-deck-slide-${id}`}
      id={`run-deck-slide-${id}`}
    >
      <div className="atlas-deck-slide__header">
        <div>
          <p className="eyebrow">{eyebrow}</p>
          <h3>{title}</h3>
        </div>
        {action ? <div className="print:hidden">{action}</div> : null}
      </div>
      {children}
      {timeSemantics ? (
        <TimeSemanticsLabel
          className="mt-4"
          epochSemantics={timeSemantics.epochSemantics}
          payloadAsOf={timeSemantics.payloadAsOf}
          txAt={timeSemantics.txAt}
          validAt={timeSemantics.validAt}
        />
      ) : null}
      {sourceBasis ? (
        <dl
          className="border-line text-muted mt-4 grid gap-2 border-t pt-3 text-xs sm:grid-cols-2"
          data-run-deck-source-basis={projectionHash ?? "not_established"}
          data-run-deck-source-basis-may-authorize={String(
            sourceBasis.mayAuthorize,
          )}
          data-run-deck-source-basis-reason={
            sourceBasis.projection === null ? sourceBasis.reason : undefined
          }
          data-run-deck-source-basis-status={runDeckBasisLabel(sourceBasis)}
          data-testid="run-deck-source-basis"
        >
          <div>
            <dt>{copy.sourceBasisHash}</dt>
            <dd className="font-mono break-all">
              {projectionHash ?? "not_established"}
            </dd>
          </div>
          <div>
            <dt>{copy.sourceBasisRule}</dt>
            <dd className="font-mono break-all">
              {projectionRuleVersion ?? "not_established"}
            </dd>
          </div>
          <div>
            <dt>{copy.sourceBasisStatus}</dt>
            <dd>
              {sourceBasis.projection !== null
                ? copy.sourceBasisCurrent
                : copy.sourceBasisNotEstablished}
            </dd>
          </div>
          {sourceBasis.projection === null ? (
            <div className="sm:col-span-2">
              <p className="font-semibold">{copy.sourceBasisLimitation}</p>
            </div>
          ) : null}
          <div>
            <dt>{copy.sourceBasisAuthority}</dt>
            <dd>{copy.sourceBasisNo}</dd>
          </div>
          <div>
            <dt>{copy.sourceBasisAudience}</dt>
            <dd>{intendedAudiences?.join(", ") ?? "not_established"}</dd>
          </div>
          <div>
            <dt>{copy.sourceBasisReport}</dt>
            <dd>
              {sourceBasis.reportHref ? (
                <a href={sourceBasis.reportHref}>{sourceBasis.reportHref}</a>
              ) : (
                "not_established"
              )}
            </dd>
          </div>
        </dl>
      ) : null}
    </section>
  );
}

export function AtlasRunDeck({
  copy = DEFAULT_ATLAS_RUN_DECK_COPY,
  deck,
  deckRef,
  onExportSlide,
  rootId = "run-deck-root",
  sourceBasis,
  testId = "run-deck-page",
  timeSemantics,
}: {
  copy?: AtlasRunDeckCopy;
  deck: RunDeckSnapshot;
  deckRef?: React.Ref<HTMLDivElement>;
  onExportSlide?: (id: AtlasRunDeckSlideId) => void;
  rootId?: string;
  sourceBasis?: RunDeckSourceBasis;
  testId?: string;
  timeSemantics?: RunDeckTimeSemantics;
}) {
  const supportingContext = deck.tradeoff.supportingContext ?? [];
  const reviewContext = deck.tradeoff.reviewContext ?? [];

  function renderExportAction(id: AtlasRunDeckSlideId) {
    if (!onExportSlide) {
      return null;
    }
    return (
      <Button
        size="sm"
        type="button"
        variant="ghost"
        onClick={() => {
          onExportSlide(id);
        }}
      >
        {copy.exportSlide}
      </Button>
    );
  }

  return (
    <div className="atlas-deck" data-testid={testId} id={rootId} ref={deckRef}>
      <DeckSlide
        action={renderExportAction("cover")}
        copy={copy}
        eyebrow={deck.cover.eyebrow}
        id="cover"
        sourceBasis={sourceBasis}
        timeSemantics={timeSemantics}
        title={deck.cover.title}
      >
        <div className="atlas-deck-cover">
          <AtlasBrand size={48} variant="mark" />
          <p className="atlas-deck-cover__subtitle">{deck.cover.subtitle}</p>
          <p className="atlas-deck-cover__headline">{deck.verdict.headline}</p>
          <div className="atlas-deck-pill-row">
            {deck.fixture_authority !== undefined ? (
              <Badge
                data-fixture-authority={deck.fixture_authority}
                data-testid="atlas-fixture-authority"
                kind="warn"
              >
                {deck.fixture_authority}
              </Badge>
            ) : null}
            <Badge kind="neutral">{deck.verdict.status}</Badge>
            <Badge
              data-governance-blocker-source={
                deck.report.governanceBlockerProjection?.source ?? "unavailable"
              }
              data-governance-blocker-state={
                deck.report.governanceBlockerProjection?.state ?? "unknown"
              }
              kind="neutral"
            >
              {deck.verdict.blockers}
            </Badge>
          </div>
        </div>
      </DeckSlide>

      <DeckSlide
        action={renderExportAction("verdict")}
        copy={copy}
        eyebrow={
          copy.ownerDecisionEyebrow ??
          DEFAULT_ATLAS_RUN_DECK_COPY.ownerDecisionEyebrow ??
          "Owner decision"
        }
        id="verdict"
        sourceBasis={sourceBasis}
        timeSemantics={timeSemantics}
        title={
          copy.ownerDecisionTitle ??
          DEFAULT_ATLAS_RUN_DECK_COPY.ownerDecisionTitle ??
          "Decision label supplied by the owner"
        }
      >
        <div className="atlas-deck-grid atlas-deck-grid--two">
          <div className="atlas-deck-spotlight">
            <span>
              {copy.ownerDecision ??
                DEFAULT_ATLAS_RUN_DECK_COPY.ownerDecision ??
                "Owner decision"}
            </span>
            <strong>{deck.verdict.verdict}</strong>
            <p>{deck.verdict.headline}</p>
          </div>
          <div className="atlas-deck-stack">
            <div className="compact-metric">
              <span>{copy.confidence}</span>
              <strong>{deck.verdict.confidence}</strong>
            </div>
            <div className="compact-metric">
              <span>{copy.blockerState}</span>
              <strong>{deck.verdict.blockers}</strong>
            </div>
          </div>
        </div>
      </DeckSlide>

      <DeckSlide
        action={renderExportAction("metrics")}
        copy={copy}
        eyebrow={copy.metricsEyebrow}
        id="metrics"
        sourceBasis={sourceBasis}
        timeSemantics={timeSemantics}
        title={deck.metrics.title}
      >
        <div className="atlas-deck-grid atlas-deck-grid--metrics">
          {deck.metrics.cards.map((card) => (
            <div key={card.label} className="atlas-deck-stat">
              <span>{card.label}</span>
              <strong>
                {card.kind === "quantity" ? (
                  <span data-quantity-metric-id={card.quantity.metric_id}>
                    <Quantity value={card.quantity} variant="dense" />
                  </span>
                ) : (
                  card.value
                )}
              </strong>
            </div>
          ))}
        </div>
        {deck.report.impactRows.length > 0 ? (
          <div className="atlas-deck-grid atlas-deck-grid--metrics mt-4">
            {deck.report.impactRows.map((row) => (
              <div key={row.label} className="atlas-deck-stat">
                <span>{row.label}</span>
                <strong>
                  <Quantity value={row.quantity} variant="dense" />
                </strong>
              </div>
            ))}
          </div>
        ) : null}
      </DeckSlide>

      <DeckSlide
        action={renderExportAction("tradeoff")}
        copy={copy}
        eyebrow={
          copy.decisionContextEyebrow ??
          DEFAULT_ATLAS_RUN_DECK_COPY.decisionContextEyebrow ??
          "Decision context"
        }
        id="tradeoff"
        sourceBasis={sourceBasis}
        timeSemantics={timeSemantics}
        title={deck.tradeoff.title}
      >
        <div className="atlas-deck-grid atlas-deck-grid--two">
          <div className="atlas-deck-lane">
            <p className="eyebrow">
              {copy.supportingOwnerEvidence ??
                DEFAULT_ATLAS_RUN_DECK_COPY.supportingOwnerEvidence ??
                "Supporting owner evidence"}
            </p>
            {supportingContext.map((item) => (
              <p key={item}>{item}</p>
            ))}
          </div>
          <div className="atlas-deck-lane">
            <p className="eyebrow">
              {copy.reviewContext ??
                DEFAULT_ATLAS_RUN_DECK_COPY.reviewContext ??
                "Review context"}
            </p>
            {reviewContext.map((item) => (
              <p key={item}>{item}</p>
            ))}
          </div>
        </div>
      </DeckSlide>

      <DeckSlide
        action={renderExportAction("evidence")}
        copy={copy}
        eyebrow={copy.evidenceEyebrow}
        id="evidence"
        sourceBasis={sourceBasis}
        timeSemantics={timeSemantics}
        title={deck.evidence.title}
      >
        <div className="atlas-deck-grid atlas-deck-grid--evidence">
          <blockquote className="atlas-deck-quote">
            “{deck.evidence.quote}”
          </blockquote>
          <div className="atlas-deck-stack">
            <p>{deck.evidence.body}</p>
            <Badge kind="neutral">{deck.evidence.provenance}</Badge>
          </div>
        </div>
      </DeckSlide>

      <DeckSlide
        action={renderExportAction("closing")}
        copy={copy}
        eyebrow={copy.closingEyebrow}
        id="closing"
        sourceBasis={sourceBasis}
        timeSemantics={timeSemantics}
        title={copy.closingTitle}
      >
        <div className="atlas-deck-grid atlas-deck-grid--two">
          <div className="atlas-deck-closing">
            <AtlasBrand size={48} variant="mark" />
            <p className="atlas-deck-cover__headline">
              {deck.close.nextAction}
            </p>
            <p>{deck.close.commentWindow}</p>
          </div>
          <div className="atlas-deck-lane">
            <p className="eyebrow">{copy.dependencies}</p>
            {deck.close.downstreamDependencies.map((item) => (
              <p key={item}>{item}</p>
            ))}
          </div>
        </div>
      </DeckSlide>
    </div>
  );
}
