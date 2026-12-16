import { render, screen } from "@testing-library/react";

const { useClerkHistoryMock } = vi.hoisted(() => ({
  useClerkHistoryMock: vi.fn(),
}));

vi.mock("../hooks/useClerkHistory", () => ({
  useClerkHistory: (...args: unknown[]) => useClerkHistoryMock(...args),
}));

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    locale: "en",
    t: (key: string) => key,
  }),
}));

import { ConversationHistorySearch } from "./ConversationHistorySearch";

describe("ConversationHistorySearch local retention", () => {
  beforeEach(() => {
    useClerkHistoryMock.mockReturnValue({
      searchQuery: "",
      setSearchQuery: vi.fn(),
      searchResults: [],
      loadSession: vi.fn(),
      deleteSession: vi.fn(),
      newSession: vi.fn(),
      totalSessions: 0,
    });
  });

  it("explains that saved conversations are local to this browser and expire", () => {
    render(<ConversationHistorySearch />);

    expect(screen.getByRole("note")).toHaveTextContent(
      "clerk.localHistoryNotice",
    );
  });
});
