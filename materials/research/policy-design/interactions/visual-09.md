# Visual 09 — Put unresolved launch recovery first in `/compose`

*Candidate research. JSX order only. No live run was exercised.*

## Decision

Retire the decorative hero as lead and make `/compose` task first. With no `fromRun` or explicit mode override, show the natural language request form first. When a launch acknowledgement is unresolved, put that recovery state first and keep one review seam. This page composes runtime runs, separate from [document editing](visual-07.md). Broader framing lives in `../synthesis.md`, `../service-01.md` and `../designlab-00.md`.

## Confirmed path

`LaunchRunPage::LaunchRunPage` defaults unparameterized `/compose` to natural language. JSX source order puts the hero (`LaunchRunPage.tsx:319–478`) before the real mode section (`:480–501`). It has a gradient, provenance strip, large heading, repeated mode/model metrics, guardrail rows and five numbered `ComposerJourneyStep` divs. Only the current mode is selected. Evidence, guardrails and launch are always active-styled. The divs are static.

`ComposerModeSections.tsx::NaturalLanguageComposerSection` owns the request, model, budget, constraints, data bindings and preflight. Recovery scope requires authenticated tenant, cell and user. `api/hooks/useLaunchNlRun.ts::useLaunchNlRun` calls `controlPreAdmissionRecovery.ts::claim`, which stores body digest and idempotency key before POST. Same-body retry reuses the key. A changed body is blocked before POST while unresolved. `ControlPreAdmissionRecoveryNotice.tsx::ControlPreAdmissionRecoveryNotice` follows the section heading and `DraftNotice`. Current headings are “Draft a grounded natural-language run” and “Launch recovery,” with “Launch NL run” as the submit action. The pending notice already says to retry only the exact same request. It does not show whether the built request body matches the retained digest. Completed-run links require admitted attempt, completed job and fresh tenant/cell/job detail. Partial candidate links also require resolved refs. Resume uses a separate scoped control-job status and requires launch permission, paused job, originating attempt and selected checkpoint. Dashboard README records these limits at `README.md:225–245`.

The gap is `surface_missing` for showing which action matches an unresolved request. Runtime owns the retry and access checks. The first composition does not show which request remains bound.

## Comparators and options

GOV.UK limits task lists to complex services with multi-session or order-choice needs and advises simplifying first. [Task list guidance](https://design-system.service.gov.uk/components/task-list/) does not fit these static cards. Carbon reserves progress indicators for linear flows of three or more steps with explicit states. [Progress guidance](https://www.carbondesignsystem.com/building-blocks/core/components/progress-indicator/guidelines) exposes the mismatch between current styling and progress. GOV.UK’s check-answers pattern supports a compact review with relevant values and precise edit/submit actions. [Check answers](https://design-system.service.gov.uk/patterns/check-answers/) is the closer seam.

HCP Terraform distinguishes speculative plans that cannot apply from standard plans requiring confirmation or eligible auto-apply. Its UI gates controls by run state and permission. [Run modes](https://developer.hashicorp.com/terraform/cloud-docs/workspaces/run/modes-and-options), [run states](https://developer.hashicorp.com/terraform/cloud-docs/workspaces/run/states), and [run controls](https://developer.hashicorp.com/terraform/cloud-docs/workspaces/run/manage) offer an operational precedent, not a policy authority model.

Keeping the hero and correcting step styling would retain a false journey. Replace the hero and rail with the current task title, one compact provenance strip, and the form or recovery state. Keep preflight and budget beside the fields they constrain.

## Proposed interaction and discriminator

With no unresolved attempt, the first task object is the natural language request form. With an unresolved attempt, show attempt status separately from job state and put the attempt ID first. Keep admitted/paused visibly mixed. Distinguish unverified, refused and failed. Compare the current built request body with the retained digest. If it matches, relabel submit “Retry exact request.” If it differs, explain that another request cannot be sent until the prior intent is reconciled. The stored digest cannot restore request contents. Return to ordinary submit only after the owner-bound recovery key clears through a qualifying resolved receipt or affirmative no-attempt response.

A failed, denied or cross-scope read must expose no run link. A missing or mismatched checkpoint must expose no Resume. Keep Runtime as owner of status and permission. Present status in text, preserve keyboard order and focus, retain the current `aria-live` announcement, and use no animated journey.

Until the following semantic discriminator is verified, `semantic_test_missing`. Drop the response after a launch with a recorded body and key. Retrying the unchanged body must reuse the key without making a second attempt. Changing one field must show a block and send no POST. A fresh run read with the wrong tenant, cell or job must withhold the run link. Separately, an invalid or foreign control-job read, or missing/mismatched checkpoint, must withhold Resume. The control removes only the hero. Request, key, scope, permissions and responses stay fixed. Compare status and emitted request, not screenshots alone. Falsify this recommendation if the UI already exposes the body-match state before submit, or if real use needs an order-independent multi-session task list.

Pattern pass: P03 projection, P04 status, P05 authority, P10 semantic evidence, P13 proportional scope.
