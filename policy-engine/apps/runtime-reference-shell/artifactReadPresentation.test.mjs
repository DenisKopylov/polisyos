import assert from "node:assert/strict";
import test from "node:test";

import {
  ARTIFACT_CONTENT_MAX_BYTES,
  ARTIFACT_CONTENT_MIN_BYTES,
  ARTIFACT_LINEAGE_MAX_DEPTH,
  ARTIFACT_LINEAGE_MAX_NODES,
  boundedInteger,
  describeArtifactContent,
  describeArtifactLineage,
} from "./artifactReadPresentation.js";

test("artifact read bounds accept only integers within the API query bounds", () => {
  assert.equal(
    boundedInteger(ARTIFACT_CONTENT_MIN_BYTES, 1024, 2_000_000),
    1024,
  );
  assert.equal(
    boundedInteger(ARTIFACT_CONTENT_MAX_BYTES, 1024, 2_000_000),
    2_000_000,
  );
  assert.equal(
    boundedInteger(ARTIFACT_CONTENT_MIN_BYTES - 1, 1024, 2_000_000),
    null,
  );
  assert.equal(
    boundedInteger(ARTIFACT_CONTENT_MAX_BYTES + 1, 1024, 2_000_000),
    null,
  );
  assert.equal(boundedInteger(2048.5, 1024, 2_000_000), null);
  assert.equal(boundedInteger(Number.NaN, 1024, 2_000_000), null);
  assert.equal(boundedInteger(ARTIFACT_LINEAGE_MAX_DEPTH, 1, 256), 256);
  assert.equal(boundedInteger(ARTIFACT_LINEAGE_MAX_NODES, 1, 20_000), 20_000);
});

test("artifact content status follows the API truncation flag and size fields", () => {
  assert.match(
    describeArtifactContent({
      artifact: { max_bytes: 1024, size_bytes: 4096, truncated: true },
    }),
    /truncated content preview.*limited to 1024 bytes.*4096 bytes/u,
  );
  assert.match(
    describeArtifactContent({
      artifact: { max_bytes: 8192, size_bytes: 4096, truncated: false },
    }),
    /complete content preview \(4096 bytes\)/u,
  );
  assert.match(describeArtifactContent({ artifact: {} }), /does not report/u);
});

test("lineage status preserves the API completeness signal and requested scope", () => {
  assert.match(
    describeArtifactLineage(
      { lineage: { is_complete: false, nodes: [{}, {}], total_nodes: 9 } },
      { maxDepth: 16, maxNodes: 500 },
    ),
    /depth 16 and node cap 500.*incomplete.*2 nodes returned, API reports 9 total nodes/u,
  );
  assert.match(
    describeArtifactLineage(
      { lineage: { is_complete: true, nodes: [{}, {}], total_nodes: 2 } },
      { maxDepth: 256, maxNodes: 20_000 },
    ),
    /depth 256 and node cap 20000.*complete/u,
  );
  assert.match(
    describeArtifactLineage({}, { maxDepth: 1, maxNodes: 1 }),
    /does not report/u,
  );
});
