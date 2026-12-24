import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";

import type { ModelProfileInfo } from "@/api/hooks/useLlmProfiles";

const submitMock = vi.fn();

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key}:${JSON.stringify(values)}` : key,
  }),
}));

import { ChatInput } from "./ChatInput";

const profiles: ModelProfileInfo[] = [
  {
    base_url: "https://first.example/v1",
    description: "First recipient",
    display_name: "Shared model",
    enabled: true,
    input_cost_per_mtoken_usd: 0.2,
    model_id: "vendor/shared-model",
    output_cost_per_mtoken_usd: 0.5,
    profile_id: "first_profile",
    provider: "provider_a",
  },
  {
    base_url: "https://second.example/v1",
    description: "Second recipient",
    display_name: "Shared model",
    enabled: true,
    input_cost_per_mtoken_usd: null,
    model_id: "vendor/shared-model",
    output_cost_per_mtoken_usd: null,
    profile_id: "second_profile",
    provider: "provider_b",
  },
];

function ChatInputHarness({
  framingPending = false,
}: {
  framingPending?: boolean;
} = {}) {
  const [profileId, setProfileId] = useState<string | null>(null);
  const [draftQuestion, setDraftQuestion] = useState("");
  const [domainHint, setDomainHint] = useState("");
  const [reviewFraming, setReviewFraming] = useState(false);
  const selectedProfile =
    profiles.find((profile) => profile.profile_id === profileId) ?? null;
  return (
    <ChatInput
      draftQuestion={draftQuestion}
      domainHint={domainHint}
      framingPending={framingPending}
      reviewFraming={reviewFraming}
      onDraftQuestionChange={setDraftQuestion}
      onDomainHintChange={setDomainHint}
      onReviewFramingChange={setReviewFraming}
      onProfileChange={setProfileId}
      onSubmit={submitMock}
      profiles={profiles}
      profilesLoading={false}
      selectedProfile={selectedProfile}
    />
  );
}

describe("Clerk chat model recipient", () => {
  beforeEach(() => submitMock.mockClear());

  it("requires a profile choice and displays the exact selected recipient", () => {
    render(<ChatInputHarness />);
    const send = screen.getByRole("button", { name: "clerk.chatSubmit" });
    expect(send).toBeDisabled();

    fireEvent.change(screen.getByLabelText("clerk.modelProfileLabel"), {
      target: { value: "second_profile" },
    });
    expect(screen.getByText(/second\.example\/v1/u)).toBeInTheDocument();
    expect(
      screen.getByText("pages.composer.modelOutputCandidate"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.composer.inputCostUnknown"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("pages.composer.totalCostCapNotEnforced"),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("clerk.chatPlaceholder"), {
      target: { value: "Check this policy." },
    });
    expect(send).toBeEnabled();
  });

  it("submits only after an exact profile is selected", () => {
    render(<ChatInputHarness />);
    fireEvent.change(screen.getByLabelText("clerk.modelProfileLabel"), {
      target: { value: "first_profile" },
    });
    fireEvent.change(screen.getByPlaceholderText("clerk.chatPlaceholder"), {
      target: { value: "Check this policy." },
    });
    fireEvent.click(screen.getByRole("button", { name: "clerk.chatSubmit" }));

    expect(submitMock).toHaveBeenCalledWith(
      "Check this policy.",
      undefined,
      false,
    );
  });

  it("keeps the draft and proposes a local frame without requiring a model profile", () => {
    render(<ChatInputHarness />);
    fireEvent.click(
      screen.getByRole("checkbox", { name: "clerk.framing.optIn" }),
    );
    fireEvent.change(screen.getByPlaceholderText("clerk.chatPlaceholder"), {
      target: { value: "Check this policy." },
    });

    const review = screen.getByRole("button", {
      name: "clerk.framing.request",
    });
    expect(review).toBeEnabled();
    fireEvent.click(review);

    expect(submitMock).toHaveBeenCalledWith(
      "Check this policy.",
      undefined,
      true,
    );
    expect(screen.getByPlaceholderText("clerk.chatPlaceholder")).toHaveValue(
      "Check this policy.",
    );
    expect(screen.getByText("clerk.framing.localPreview")).toBeInTheDocument();
  });

  it("prevents a duplicate proposal while keeping the draft editable", () => {
    render(<ChatInputHarness framingPending />);
    fireEvent.click(
      screen.getByRole("checkbox", { name: "clerk.framing.optIn" }),
    );
    fireEvent.change(screen.getByPlaceholderText("clerk.chatPlaceholder"), {
      target: { value: "Check this policy." },
    });

    expect(
      screen.getByPlaceholderText("clerk.chatPlaceholder"),
    ).not.toBeDisabled();
    expect(
      screen.getByRole("button", { name: "clerk.framing.request" }),
    ).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "clerk.framing.request" }),
    );
    expect(submitMock).not.toHaveBeenCalled();
  });

  it("does not preview a custom domain that the framing protocol cannot bind", () => {
    render(<ChatInputHarness />);
    fireEvent.click(
      screen.getByRole("checkbox", { name: "clerk.framing.optIn" }),
    );
    fireEvent.change(
      screen.getByRole("combobox", { name: "clerk.chatDomainHint" }),
      { target: { value: "labor" } },
    );
    fireEvent.change(screen.getByPlaceholderText("clerk.chatPlaceholder"), {
      target: { value: "Check this policy." },
    });

    expect(
      screen.getByRole("button", { name: "clerk.framing.request" }),
    ).toBeDisabled();
    expect(
      screen.getByText("clerk.framing.domainNotInProtocol"),
    ).toBeInTheDocument();
    expect(submitMock).not.toHaveBeenCalled();
  });
});
