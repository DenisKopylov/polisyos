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
        "A snapshot alone cannot establish that the measurements represent the model inputs.",
      measurementBasisTitle: "Measurement basis",
      assumptionsOnly:
        "No measurements were used. The inputs come from assumptions in the selected framing.",
      measuredInputs: "Replayed measured inputs",
      assumedInputs: "Assumed inputs",
      notEstablished: "Not established",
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
        "Сам знімок не підтверджує, що вимірювання відповідають входам моделі.",
      measurementBasisTitle: "Підстава використання вимірювань",
      assumptionsOnly:
        "Вимірювання не використовувалися. Входи взято з припущень обраної постановки.",
      measuredInputs: "Повторно прочитані виміряні входи",
      assumedInputs: "Входи, задані як припущення",
      notEstablished: "Не встановлено",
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
      measurementBasisTitle,
      assumptionsOnly,
      measuredInputs,
      assumedInputs,
      notEstablished,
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
      const measurementBasis = within(content).getByTestId(
        "capacity-measurement-basis",
      );
      expect(
        within(measurementBasis).getByRole("heading", {
          name: measurementBasisTitle,
        }),
      ).toBeVisible();
      expect(within(measurementBasis).getByText(assumptionsOnly)).toBeVisible();
      expect(within(measurementBasis).getByText(measuredInputs)).toBeVisible();
      expect(within(measurementBasis).getByText(assumedInputs)).toBeVisible();
      expect(
        within(measurementBasis).getAllByText(notEstablished),
      ).toHaveLength(2);
      expect(within(measurementBasis).getByText("0")).toBeVisible();
      expect(within(measurementBasis).getByText("2")).toBeVisible();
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

  it.each([
    {
      mode: "author_assignment",
      measured: 1,
      assumed: 1,
      description:
        "Historical measurements were replayed, but the framing author assigned them to model inputs. That assignment was not independently checked.",
    },
    {
      mode: "declared_inputs_matched",
      measured: 2,
      assumed: 0,
      description:
        "Historical measurements were replayed and matched the selected model's declared input ports.",
    },
  ] as const)(
    "distinguishes $mode measurement basis",
    ({ mode, measured, assumed, description }) => {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
      const record = candidateCapacityCaseFixture();
      record.measurement_basis = {
        ...record.measurement_basis,
        mode,
        measured_input_count: measured,
        assumed_input_count: assumed,
      };
      render(
        <LocaleProvider>
          <CandidateCapacity caseRecord={record} />
        </LocaleProvider>,
      );

      const measurementBasis = screen.getByTestId("capacity-measurement-basis");
      expect(within(measurementBasis).getByText(description)).toBeVisible();
      const terms = within(measurementBasis).getAllByRole("term");
      const values = within(measurementBasis).getAllByRole("definition");
      expect(terms[0]).toHaveTextContent("Replayed measured inputs");
      expect(terms[1]).toHaveTextContent("Assumed inputs");
      expect(values[0]).toBeVisible();
      expect(values[1]).toBeVisible();
      expect(values[0]).toHaveTextContent(new RegExp(`^${measured}$`));
      expect(values[1]).toHaveTextContent(new RegExp(`^${assumed}$`));
      expect(
        within(measurementBasis).getAllByText("Not established"),
      ).toHaveLength(2);
    },
  );
});
