import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import type { ChatMessage } from "../state/useChatStore";

const { useChatStoreMock } = vi.hoisted(() => ({
  useChatStoreMock: vi.fn(),
}));

vi.mock("../state/useChatStore", () => ({
  useChatStore: (...args: unknown[]) => useChatStoreMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({ t: (key: string) => key }),
}));

import {
  ExportConversation,
  toJson,
  toMarkdown,
  toPlainText,
} from "./ExportConversation";

const quotedText =
  'The source says "may" and preserves “must”.\nKeep both lines.';
const framingSelection = {
  caseId: "framing-case-1",
  frameId: "frame-1",
  frameScopeRef: `sha256:${"b".repeat(64)}`,
  revisionRef: {
    artifact_id: "revision-1",
    kind: "polisyos.problem_framing.revision.v2",
    manifest_profile_sha256: `sha256:${"a".repeat(64)}`,
    media_type: "application/json",
  },
} as const;

const messages: ChatMessage[] = [
  {
    id: "user-1",
    role: "user",
    content: quotedText,
    timestamp: Date.parse("2026-12-16T10:00:00.000Z"),
  },
  {
    id: "system-1",
    role: "system",
    content: "Candidate response: “quoted source” remains intact.",
    timestamp: Date.parse("2026-12-16T10:01:00.000Z"),
    runId: "run-1",
    runStatus: "candidate",
    framingSelection,
  },
];

function readBlobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("Failed to read export blob"));
    reader.onload = () => resolve(String(reader.result));
    reader.readAsText(blob);
  });
}

describe("ExportConversation", () => {
  beforeEach(() => {
    useChatStoreMock.mockReturnValue({ messages });
  });

  it("preserves message content and wire roles in all conversation formats", () => {
    expect(toMarkdown(messages)).toContain(quotedText);
    expect(toPlainText(messages)).toContain(quotedText);
    expect(toMarkdown(messages)).toContain(
      "Framing candidate: case framing-case-1",
    );
    expect(toPlainText(messages)).toContain(
      "Framing candidate: case framing-case-1",
    );

    const exported = JSON.parse(toJson(messages)) as {
      messages: {
        id: string;
        role: string;
        content: string;
        timestamp: string | null;
        runId?: string;
        runStatus?: string;
        framingSelection?: typeof framingSelection;
      }[];
    };
    expect(exported.messages).toEqual([
      {
        id: "user-1",
        role: "user",
        content: quotedText,
        timestamp: "2026-12-16T10:00:00.000Z",
      },
      {
        id: "system-1",
        role: "system",
        content: "Candidate response: “quoted source” remains intact.",
        timestamp: "2026-12-16T10:01:00.000Z",
        runId: "run-1",
        runStatus: "candidate",
        framingSelection,
      },
    ]);
  });

  it("exports full message instants as UTC with millisecond precision", () => {
    const preciseMessages: ChatMessage[] = [
      {
        ...messages[0]!,
        timestamp: Date.parse("2026-12-16T10:00:00.123Z"),
      },
    ];

    expect(toMarkdown(preciseMessages)).toContain(
      "Message recorded at (UTC): 2026-12-16T10:00:00.123Z",
    );
    expect(toPlainText(preciseMessages)).toContain(
      "[USER] Message recorded at (UTC): 2026-12-16T10:00:00.123Z",
    );
    expect(
      (
        JSON.parse(toJson(preciseMessages)) as {
          messages: { timestamp: string }[];
        }
      ).messages[0]?.timestamp,
    ).toBe("2026-12-16T10:00:00.123Z");
  });

  it("keeps export timestamps unchanged when the client time zone changes", () => {
    const preciseMessages: ChatMessage[] = [
      {
        ...messages[0]!,
        timestamp: Date.parse("2026-12-16T10:00:00.123Z"),
      },
    ];
    const previousTimeZone = process.env.TZ;
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2030-01-02T03:04:05.678Z"));

    try {
      process.env.TZ = "Pacific/Auckland";
      const ahead = [
        toMarkdown(preciseMessages),
        toPlainText(preciseMessages),
        toJson(preciseMessages),
      ];
      process.env.TZ = "America/Los_Angeles";
      const behind = [
        toMarkdown(preciseMessages),
        toPlainText(preciseMessages),
        toJson(preciseMessages),
      ];

      expect(behind).toEqual(ahead);
    } finally {
      if (previousTimeZone === undefined) {
        delete process.env.TZ;
      } else {
        process.env.TZ = previousTimeZone;
      }
      vi.useRealTimers();
    }
  });

  it("keeps a missing message time unknown instead of using the export time", () => {
    const exportInstant = new Date("2030-01-02T03:04:05.678Z");
    vi.useFakeTimers();
    vi.setSystemTime(exportInstant);
    try {
      const missingTimestamp = {
        ...messages[0]!,
        timestamp: undefined,
      } as unknown as ChatMessage;

      expect(toMarkdown([missingTimestamp])).toContain(
        "Message recorded at (UTC): Time unavailable",
      );
      expect(toPlainText([missingTimestamp])).toContain(
        "[USER] Message recorded at (UTC): Time unavailable",
      );

      const exported = JSON.parse(toJson([missingTimestamp])) as {
        exportedAt: string;
        messages: { timestamp: string | null }[];
      };
      expect(exported.exportedAt).toBe(exportInstant.toISOString());
      expect(exported.messages[0]?.timestamp).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("downloads Markdown, JSON, and plain text with their matching content types", async () => {
    const user = userEvent.setup();
    const created: Blob[] = [];
    const downloads: HTMLAnchorElement[] = [];
    const createObjectUrl = vi
      .spyOn(URL, "createObjectURL")
      .mockImplementation((blob) => {
        if (!(blob instanceof Blob)) {
          throw new TypeError("Conversation export must produce a Blob");
        }
        created.push(blob);
        return "blob:conversation-" + String(created.length);
      });
    const revokeObjectUrl = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        downloads.push(this);
      });

    try {
      render(<ExportConversation />);
      expect(screen.getByText("clerk.downloadConversationTitle")).toBeVisible();

      await user.click(
        screen.getByRole("button", {
          name: "clerk.downloadConversationMarkdown",
        }),
      );
      await user.click(
        screen.getByRole("button", {
          name: "clerk.downloadConversationJson",
        }),
      );
      await user.click(
        screen.getByRole("button", {
          name: "clerk.downloadConversationPlainText",
        }),
      );

      const filenames = downloads.map(({ download }) => download);
      expect(filenames).toHaveLength(3);
      expect(filenames[0]).toMatch(
        /^polisyos-conversation-\d{4}-\d{2}-\d{2}\.md$/,
      );
      expect(filenames[1]).toMatch(
        /^polisyos-conversation-\d{4}-\d{2}-\d{2}\.json$/,
      );
      expect(filenames[2]).toMatch(
        /^polisyos-conversation-\d{4}-\d{2}-\d{2}\.txt$/,
      );
      expect(created.map((blob) => blob.type)).toEqual([
        "text/markdown",
        "application/json",
        "text/plain",
      ]);
      expect(await readBlobText(created[0]!)).toContain(quotedText);
      expect(
        JSON.parse(await readBlobText(created[1]!)).messages[0],
      ).toMatchObject({
        role: "user",
        content: quotedText,
      });
      expect(await readBlobText(created[2]!)).toContain(quotedText);
      expect(revokeObjectUrl).toHaveBeenCalledTimes(3);
    } finally {
      createObjectUrl.mockRestore();
      revokeObjectUrl.mockRestore();
      click.mockRestore();
    }
  });
});
