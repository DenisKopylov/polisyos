# PolicyOS work plan and research

[Project](../README.md) · [Reading and reuse](../LICENSE) · [Evidence boundaries](../policy-engine/docs/explanation/policy-design-evidence-boundaries.md)

Start with [the current sequence after Stand 2](PolicyOS_Работа_1_2/Переход-1.2.1.md#now).
It describes what can proceed, the outstanding import check, and which decisions
still need additional evidence. The working records retain their original
language, identifiers and historical results.

## Follow a decision

| Question | Entry point |
| --- | --- |
| What does the system do? | [Short guide to the main concepts](PolicyOS_Работа_1_2/Как%20устроен%20PolicyOS.md) |
| What was planned? | [Original execution order](PolicyOS_Исполнение_1_2/Порядок%20исполнения.md), [task map](PolicyOS_Исполнение_1_2/Карта%20задач.csv), [dependency graph](PolicyOS_Исполнение_1_2/План.json) |
| What did the cloud run and local repairs show? | [Stand 2 analysis and 52 findings](PolicyOS_Работа_1_2/Стенд-2/Разбор%20Стенда-2.md#s2-local), [run summary](PolicyOS_Работа_1_2/Стенд-2/summary.json) |
| Which checks remain? | [117 later cards and their criteria](PolicyOS_Работа_1_2/Проверки%20по%20всему%20плану.md#future), [research tasks Д85–Д102](PolicyOS_Работа_1_2/Исследовательские%20задачи.md#next) |
| How did the research affect design? | [Process and agent analysis](PolicyOS_Работа_1_2/Исследование%20процессов%20и%20агентов.md), [synthesis](research/policy-design/synthesis.md), [methods and limitations](research/policy-design/README.md) |

For offline reading, keep the directory structure and open the
[post-exercise navigator](PolicyOS_Работа_1_2/Журнал/Маршрут%20после%20Стенда-2.html)
or the [research reader](PolicyOS_Работа_1_2/Исследование%20PolicyOS.html)
locally. GitHub's source preview does not run the navigation controls.
We include the large self-contained reader so readers can search its 2,083
sections, including 269 thematic syntheses, without installing software or
running the collection tools. The Markdown notes remain available individually.

The [method and evidence catalogue](PolicyOS_Работа_1_2/17/Методы%20и%20основания.html)
records 416 method versions and seven shared components. Its review states
and historical source revision limit what can be inferred from a match.

## What this edition preserves

- **Baseline 1.2** holds 567 tasks in 37 blocks. The original graph has SHA-256
  `df87b592f27955e68d696c45ec099e2a8bdd500fab57567c2d959e836b50a4fe`.
  The [checksum list](PolicyOS_Исполнение_1_2/SHA256SUMS.txt) covers the 275
  companion files in this edition, including that graph. It does not describe
  every byte in the original distribution.
- **Working sequence 1.2.1** records ordering changes, local checks and
  limitations alongside the baseline. Read the current sequence before using
  the original instructions or interpreting an earlier status page. A local
  repair or a successful process exit alone cannot authorize publication.
- **Research** includes original notes, synthesis, collection and analysis
  methods, scripts and selected source indexes. The notes separate primary
  sources from interpretations and experiments. Research proposals remain
  candidates. References to third-party works confer no right to reuse them.

## Evidence kept outside Git

This is a review edition. It omits private operating records, credentials,
machine-specific journals, raw third-party collections and large execution
outputs. [Evidence references](evidence/) give a locator and, when available,
a size and digest for omitted targets. They cannot substitute for the original
evidence or prove that a check passed. Some historical instructions require
those private inputs. A fresh checkout alone cannot replay every exercise.

Git versions the files under this directory. Changes to an external working
folder or a private collection are not synchronized automatically. When
updating this edition, keep card IDs stable, review inputs for disclosure,
update affected links and regenerate the relevant reader or checksum list.

## Checks for authorized maintainers

With separate authorization, from the repository root, check the published
baseline and the working sequence with the following offline commands.

```sh
python3 -IB materials/PolicyOS_Исполнение_1_2/план.py check
python3 -IB materials/PolicyOS_Работа_1_2/Переход-1.2.1.py self-test
```

The first command checks files and dependencies. The second uses synthetic
cases to exercise ordering and evidence requirements. Neither establishes a
cloud result or grants permission to operate the system. Some archived
collection scripts contact external services when executed or imported.
