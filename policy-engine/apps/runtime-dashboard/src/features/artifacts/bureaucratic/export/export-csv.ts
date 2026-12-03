import { exportCsv } from "@/shared/ui/dataExport";
import {
  finiteInterval,
  finitePoint,
} from "@/shared/ui/quantity/quantity-format";

import {
  flattenBureaucraticBlocks,
  type BureaucraticDocumentAST,
} from "../ast/bureaucratic-document-ast";
import {
  describeBureaucraticBlock,
  describeBureaucraticHtml,
} from "./export-html";

const columns = [
  "packet_id",
  "manifest_profile_sha256",
  "document_id",
  "document_status",
  "watermark",
  "template_id",
  "template_version",
  "rendered_at",
  "language",
  "valid_at",
  "tx_at",
  "branch",
  "snapshot_id",
  "scenario_id",
  "block_id",
  "block_kind",
  "title",
  "text",
  "items",
  "metric_id",
  "point",
  "unit",
  "unit_system",
  "ci_80_lower",
  "ci_80_upper",
  "ci_95_lower",
  "ci_95_upper",
  "sources",
] as const;

function textCell(value: unknown) {
  if (typeof value !== "string") return "";
  const normalized = value.replace(/\r\n?/gu, "\n");
  return /^[=+@-]/u.test(normalized.trimStart())
    ? `'${normalized}`
    : normalized;
}

/** Download the same selected draft as accessible, parseable table rows. */
export function exportBureaucraticCsv(document: BureaucraticDocumentAST) {
  const scope = document.temporal_scope;
  const common = {
    packet_id: textCell(document.packet_id),
    manifest_profile_sha256: textCell(
      document.metadata?.source_manifest_profile_sha256,
    ),
    document_id: textCell(document.id),
    document_status: textCell(document.status),
    watermark: textCell(describeBureaucraticHtml(document).draftNotice),
    template_id: textCell(document.template.id),
    template_version: textCell(document.template.version),
    rendered_at: textCell(document.render_timestamp),
    language: textCell(document.language),
    valid_at: textCell(scope?.valid_at),
    tx_at: textCell(scope?.tx_at),
    branch: textCell(scope?.branch),
    snapshot_id: textCell(scope?.snapshot_id),
    scenario_id: textCell(scope?.scenario_id),
  };
  const rows = flattenBureaucraticBlocks(document).map((block) => {
    const quantity = block.quantity;
    const point = quantity?.point;
    const ci80 = finiteInterval(quantity?.uncertainty?.ci_80);
    const ci95 = finiteInterval(quantity?.uncertainty?.ci_95);
    return {
      ...common,
      block_id: textCell(block.id),
      block_kind: textCell(block.kind),
      title: textCell(block.title),
      text: textCell(block.text),
      items: JSON.stringify(block.items ?? []),
      metric_id: textCell(quantity?.metric_id),
      point: finitePoint(point) ? point : null,
      unit: textCell(quantity?.unit.code),
      unit_system: textCell(quantity?.unit.system),
      ci_80_lower: ci80?.[0],
      ci_80_upper: ci80?.[1],
      ci_95_lower: ci95?.[0],
      ci_95_upper: ci95?.[1],
      sources: JSON.stringify(
        describeBureaucraticBlock(document, block).sources,
      ),
    };
  });
  exportCsv(
    `${document.genre}-${document.packet_hash.slice(0, 12)}.csv`,
    rows,
    columns.map((key) => ({
      key,
      header: key,
      exportValue: (row) => row[key],
    })),
  );
}
