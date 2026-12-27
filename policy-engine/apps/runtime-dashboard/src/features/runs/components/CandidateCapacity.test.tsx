import { render, screen, within } from "@testing-library/react";
import { axe } from "vitest-axe";

import { LocaleProvider } from "@/shared/i18n/LocaleProvider";
import { LOCALE_STORAGE_KEY } from "@/shared/i18n/locale";
import { candidateCapacityCaseFixture } from "@/test/fixtures/candidateCapacity";

import { CandidateCapacity } from "./CandidateCapacity";

describe("CandidateCapacity", () => {
  it("exposes the comparison tables without structural accessibility violations", async () => {
    const { container } = render(
      <LocaleProvider>
        <CandidateCapacity caseRecord={candidateCapacityCaseFixture()} />
      </LocaleProvider>,
    );
    expect((await axe(container)).violations).toHaveLength(0);
  });

  it.each([
    {
      locale: "en",
      title: "Candidate capacity comparison",
      candidate: "This result supports candidate review only.",
      forecast: "The result does not forecast completed work.",
      minimumMet: "The final-period model value meets the supplied minimum.",
      minimumMissed:
        "The final-period model value is below the supplied minimum.",
      assumption:
        "The model scope, intervention values and minimum are supplied assumptions. The results depend on these inputs.",
      snapshotDerivation:
        "The snapshot identifies the source, but derivation of model inputs from its observations has not been verified.",
    },
    {
      locale: "uk",
      title: "Порівняння пропозицій щодо спроможності",
      candidate: "Цей результат призначений лише для розгляду пропозиції.",
      forecast: "Результат не прогнозує обсяг виконаної роботи.",
      minimumMet:
        "Значення моделі за останній період відповідає заданому мінімуму.",
      minimumMissed:
        "Значення моделі за останній період нижче заданого мінімуму.",
      assumption:
        "Область моделі, значення втручань і мінімум задані як припущення. Результати залежать від цих вхідних даних.",
      snapshotDerivation:
        "Знімок визначає джерело, але виведення вхідних даних моделі з його спостережень не перевірено.",
    },
  ])(
    "renders scoped model results in $locale",
    ({
      locale,
      title,
      candidate,
      forecast,
      assumption,
      snapshotDerivation,
      minimumMet,
      minimumMissed,
    }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
      const record = candidateCapacityCaseFixture();
      render(
        <LocaleProvider>
          <CandidateCapacity caseRecord={record} />
        </LocaleProvider>,
      );

      const content = screen.getByTestId("candidate-capacity");
      expect(
        within(content).getByRole("heading", { name: title }),
      ).toBeVisible();
      expect(within(content).getByText(candidate)).toBeVisible();
      expect(within(content).getByText(forecast)).toBeVisible();
      expect(within(content).getByText(assumption)).toBeVisible();
      expect(within(content).getByText(snapshotDerivation)).toBeVisible();
      expect(within(content).getByText(minimumMet)).toBeVisible();
      expect(within(content).getByText(minimumMissed)).toBeVisible();
      expect(within(content).getByText("51")).toBeVisible();
      expect(within(content).getByText("50")).toBeVisible();
      expect(within(content).getAllByText("36")).toHaveLength(2);
      expect(within(content).getByText("34")).toBeVisible();
      expect(content).toHaveTextContent(
        record.framing_revision_ref.artifact_id,
      );
      expect(content).toHaveTextContent(
        record.framing_revision_ref.manifest_profile_sha256!,
      );
      expect(content).toHaveTextContent(record.data_snapshot_ref.artifact_id);
      expect(content).toHaveTextContent(
        record.data_snapshot_ref.manifest_profile_sha256!,
      );
    },
  );
});
