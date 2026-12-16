import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

vi.mock("@/shared/i18n/LocaleProvider", () => ({
  useI18n: () => ({ t: (key: string) => key }),
}));

import { AIDiffView, type DiffSection } from "./AIDiffView";

describe("AIDiffView local edits", () => {
  it("shows the edited proposal and passes its exact text to the completion callback", async () => {
    const user = userEvent.setup();
    const section: DiffSection = {
      before: "Current wording",
      after: "Suggested wording",
      sectionLabel: "Policy text",
    };
    const onDecisionsComplete = vi.fn();

    render(
      <AIDiffView
        sections={[section]}
        onDecisionsComplete={onDecisionsComplete}
      />,
    );

    await user.click(screen.getByRole("button", { name: "clerk.diff.edit" }));
    const editor = screen.getByRole("textbox");
    const editedText = 'Edited text with a "quoted" phrase.';
    await user.clear(editor);
    await user.type(editor, editedText);
    await user.click(
      screen.getByRole("button", { name: "clerk.diff.useEditedText" }),
    );

    expect(screen.getByText(editedText)).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent(
      "clerk.diff.localEditNotice",
    );

    await user.click(
      screen.getByRole("button", { name: "clerk.diff.applyDecisions" }),
    );

    expect(onDecisionsComplete).toHaveBeenCalledWith([
      { section, decision: "edited", editedText },
    ]);
  });

  it("clears a locally edited draft when that section is rejected", async () => {
    const user = userEvent.setup();

    render(
      <AIDiffView sections={[{ before: "Current", after: "Suggested" }]} />,
    );

    await user.click(screen.getByRole("button", { name: "clerk.diff.edit" }));
    const editor = screen.getByRole("textbox");
    await user.clear(editor);
    await user.type(editor, 'Local "draft"');
    await user.click(
      screen.getByRole("button", { name: "clerk.diff.useEditedText" }),
    );
    expect(screen.getByText('Local "draft"')).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "clerk.diff.reject" }));

    expect(screen.getByText("Suggested")).toBeInTheDocument();
    expect(screen.queryByText('Local "draft"')).not.toBeInTheDocument();
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });
});
