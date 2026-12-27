import {
  buildRunPaperStatusProjection,
  renderRunPaperStatusMarkdown,
  type RunPaperStatusProjection,
} from "@/features/runs/domain/runPaperStatusProjection";
import {
  availableRunPaperCaseFixture,
  runPaperBasisBindingFixture,
  runPaperPacketFixture,
} from "@/test/fixtures/runPaper";

import {
  downloadRunPaperPacket,
  downloadRunPaperStatusMarkdown,
} from "./runPaperExport";

describe("run paper MACHINE export", () => {
  it("downloads a defensive copy of the exact captured response bytes", async () => {
    const wire = new TextEncoder().encode(' {"wire":"exact"}\n');
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    click.mockClear();
    let capturedBlob: Blob | null = null;
    vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => {
      capturedBlob = blob as Blob;
      return "blob:run-paper";
    });
    const revoke = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);

    downloadRunPaperPacket("run-1", wire);
    wire.fill(0);

    expect(click).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledWith("blob:run-paper");
    expect(capturedBlob).not.toBeNull();
    const bytes = await new Promise<ArrayBuffer>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(reader.error ?? new Error("Failed to read run paper Blob"));
      reader.onload = () => resolve(reader.result as ArrayBuffer);
      reader.readAsArrayBuffer(capturedBlob!);
    });
    expect(Array.from(new Uint8Array(bytes))).toEqual(
      Array.from(new TextEncoder().encode(' {"wire":"exact"}\n')),
    );
  });

  it("downloads the same status projection rendered by the run-paper consumer", async () => {
    const packet = runPaperPacketFixture({
      basis_binding: runPaperBasisBindingFixture("limited"),
    });
    const projection = buildRunPaperStatusProjection(packet);
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    click.mockClear();
    let capturedBlob: Blob | null = null;
    let capturedType = "";
    vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => {
      capturedBlob = blob as Blob;
      capturedType = (blob as Blob).type;
      return "blob:run-paper-status";
    });
    const revoke = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);

    downloadRunPaperStatusMarkdown("../run-1", projection);

    expect(click).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledWith("blob:run-paper-status");
    expect(capturedBlob).not.toBeNull();
    expect(capturedType).toBe("text/markdown;charset=utf-8");
    const markdown = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(
          reader.error ?? new Error("Failed to read status Markdown Blob"),
        );
      reader.onload = () => resolve(reader.result as string);
      reader.readAsText(capturedBlob!);
    });
    expect(markdown).toBe(renderRunPaperStatusMarkdown(projection));
    expect(markdown).toContain("/basis_binding/claim_currentness");
    expect(markdown).toContain("not_established");
  });

  it("exports a changed material claim and limitation for the packet audience", async () => {
    const packet = runPaperPacketFixture({
      case_record: availableRunPaperCaseFixture(),
      intended_audiences: ["reviewer", "expert"],
    });
    const record = packet.case_record as ReturnType<
      typeof availableRunPaperCaseFixture
    >;
    record.blockers[0]!.statement =
      "The estimated effect is +9 points in the sampled group.";
    record.limitations[0]!.statement =
      "This estimate does not cover residents under age 21.";
    const projection = buildRunPaperStatusProjection(packet);

    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    click.mockClear();
    let capturedBlob: Blob | null = null;
    vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => {
      capturedBlob = blob as Blob;
      return "blob:run-paper-material-update";
    });
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);

    downloadRunPaperStatusMarkdown(packet.run.run_id, projection);

    expect(click).toHaveBeenCalledTimes(1);
    expect(capturedBlob).not.toBeNull();
    const markdown = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(
          reader.error ?? new Error("Failed to read status Markdown Blob"),
        );
      reader.onload = () => resolve(reader.result as string);
      reader.readAsText(capturedBlob!);
    });
    expect(markdown).toContain("Intended audiences: reviewer, expert");
    expect(markdown).toContain(record.blockers[0]!.statement);
    expect(markdown).toContain(record.limitations[0]!.statement);
    expect(markdown).not.toContain("blocker fixture statement");
    expect(markdown).not.toContain("limitation fixture statement");
  });

  it("keeps contested and blocked projection values in the Markdown sidecar", async () => {
    const projection: RunPaperStatusProjection = {
      packetSchemaVersion: "policyos.runtime.run_paper_packet.v1",
      projectionHash: "sha256:" + "3".repeat(64),
      projectionRuleVersion: "policyos.runtime.run_paper.v1",
      runId: "projection-only-run",
      intendedAudiences: ["reviewer", "expert"],
      facts: [
        { path: "/decision/status", value: "contested" },
        { path: "/publication/status", value: "blocked" },
        { path: "/authority/may_authorize", value: false },
        { path: "/basis/claim_currentness", value: "not_established" },
      ],
    };
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    click.mockClear();
    let capturedBlob: Blob | null = null;
    vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => {
      capturedBlob = blob as Blob;
      return "blob:run-paper-restrictions";
    });
    const revoke = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);

    downloadRunPaperStatusMarkdown(projection.runId, projection);

    expect(click).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledWith("blob:run-paper-restrictions");
    expect(capturedBlob).not.toBeNull();
    const markdown = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () =>
        reject(
          reader.error ?? new Error("Failed to read status Markdown Blob"),
        );
      reader.onload = () => resolve(reader.result as string);
      reader.readAsText(capturedBlob!);
    });
    expect(markdown).toBe(renderRunPaperStatusMarkdown(projection));
    expect(markdown).toContain('| /decision/status | "contested" |');
    expect(markdown).toContain('| /publication/status | "blocked" |');
    expect(markdown).toContain("| /authority/may_authorize | false |");
    expect(markdown).toContain(
      '| /basis/claim_currentness | "not_established" |',
    );
    expect(markdown).toContain("Projection hash: " + projection.projectionHash);
  });
});
