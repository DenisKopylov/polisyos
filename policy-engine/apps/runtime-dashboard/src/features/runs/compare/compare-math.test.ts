import {
  comparabilityLabel,
  formatSignedNumber,
  hasDistribution,
  saliencePercent,
  significanceLabel,
  topDeltas,
} from "./compare-math";
import * as compareMath from "./compare-math";
import { policyDiffFixture } from "./fixtures";

describe("compare-math", () => {
  it("formats labels and signed values for diff surfaces", () => {
    expect(formatSignedNumber(0.1234)).toBe("+0.123");
    expect(formatSignedNumber(-8)).toBe("-8.00");
    expect(formatSignedNumber(0.00004)).toBe("+4.00e-5");
    expect(formatSignedNumber(-0.00004)).toBe("-4.00e-5");
    expect(formatSignedNumber(0)).toBe("+0.000");
    expect(significanceLabel("not_comparable")).toBe("not comparable");
    expect(comparabilityLabel("warning")).toBe("Comparable with warnings");
  });

  it("sorts deltas by decision salience", () => {
    const deltas = topDeltas(policyDiffFixture.deltas ?? [], 1);
    expect(deltas).toHaveLength(1);
    expect(deltas[0].metric_id).toBe("employment_rate_delta");
    expect(saliencePercent(deltas[0])).toBe(82);
  });

  it("requires an observed statistic to identify a distribution", () => {
    expect(hasDistribution({})).toBe(false);
    expect(hasDistribution({ delta_distribution: {} })).toBe(false);
    expect(
      hasDistribution({
        delta_distribution: {
          mean_shift: null,
          median_shift: Number.NaN,
          quantiles: { p90: Number.POSITIVE_INFINITY },
          ci_overlap: null,
        },
      }),
    ).toBe(false);
    expect(hasDistribution({ delta_distribution: { mean_shift: 0 } })).toBe(
      true,
    );
    expect(hasDistribution({ delta_distribution: { median_shift: 0 } })).toBe(
      true,
    );
    expect(
      hasDistribution({ delta_distribution: { quantiles: { p90: 0 } } }),
    ).toBe(true);
    expect(hasDistribution({ delta_distribution: { ci_overlap: true } })).toBe(
      true,
    );
    expect(hasDistribution({ delta_distribution: { ci_overlap: false } })).toBe(
      true,
    );
  });

  it("does not reclassify producer comparability or significance into badge tones", () => {
    expect(compareMath).not.toHaveProperty("comparabilityTone");
    expect(compareMath).not.toHaveProperty("significanceTone");
  });
});
