# Policy Design and Evidence Boundaries

> **Owner:** `team-architecture`
> **Status:** explanatory guide. Normative decisions remain in the linked system-design records.
> **Source scope:** product source at `ed1f56e838`. The paths below support inspection. The run outcomes are recorded separately in the work plan.

PolicyOS is intended to help design and assess public policy while keeping the reasons for each conclusion reviewable. Its responsibility is the scope of the claims it makes and signs. It can use another institution’s decision as evidence. The decision stays with that institution.

Read this page with the [identity and custody boundary](../system-design-decisions/policyos-identity-and-custody-boundary.md), the [causal operating system north star](../system-design-decisions/policy-design-causal-operating-system-north-star.md), and the [universal policy design vision](../system-design-decisions/universal-policy-design-system-vision-and-organizing-rules.md). Those records define the intended boundary. This page explains how to avoid claiming that an intended capability is already complete.

## What the second cloud exercise established

The exercise at `c05213485946` recorded 342 jobs. Of these, 158 returned
zero and 184 failed or returned incomplete results. These numbers describe job exits. They do not measure independent policy decisions. At `ed1f56e838`, targeted local
checks passed for 39 of the 52 findings. Thirteen remained limited by the
available inputs, authority, resources or independent review. An additional
dynamic import check outside those jobs still had incomplete coverage.

The [exercise analysis](https://github.com/DenisKopylov/polisyos/blob/codex/policyos-unified/materials/PolicyOS_Работа_1_2/Стенд-2/Разбор%20Стенда-2.md#s2-local)
distinguishes the historical run from the follow-up. A successful replay of
stored model responses does not establish how a fresh model or an independent
reviewer would decide. The release decision remains on hold.

## A conclusion needs a traceable basis

A policy conclusion is only as strong as the evidence and checks that support that particular conclusion. A useful record identifies the question and scope, the source material and its provenance, the applicable rule and version, relevant time and audience, the method and its assumptions, and any missing or disputed inputs. A reference to a source file does not show that a consumer read it or that it changed the result.

The claim models deliberately distinguish kinds of status. `ClaimSupportStatus` describes how evidence supports a claim. `ClaimPublishability` describes whether a claim may leave the runtime boundary. `BaselineComparisonStatus` describes completeness of one comparison. These are separate types in [`scientist/evidence/claims/models.py`](https://github.com/DenisKopylov/polisyos/blob/ed1f56e8382c579309a9047bd9d5716d91494d52/policy-engine/src/polisyos/scientist/evidence/claims/models.py). A value from one enum cannot substitute for the others, and none is a universal release decision.

A missing observation, an unsearched channel, an unverified source, a conflicting basis, and a failed calculation are different conditions. Keep the distinction visible to the consumer. Where evidence does not establish the claim, the output must stay unsupported, limited, disputed, blocked, or not evaluable in the relevant contract. Do not infer a fact from a missing record unless the required source coverage, time range, and retrieval path are established.

## Generated material remains a candidate

An LLM answer, a search result, a scenario, a simulation, and a numerical estimate can contribute to analysis. Their presence or fluency does not establish legal authority, source independence, causal identification, implementation feasibility, or empirical effect.

The claim source model includes explicit LLM candidate, critic, and drafter classes. The architecture vision places generated material on a candidate path until a grounding and admission path supports the intended use. A synthetic-world result can establish behavior against that synthetic world's known conditions. It cannot by itself establish a real policy's effect. For the current simulation limits, see the [causal engine explanation](causal-engine.md) and its source references.

## An implemented capability has several parts

Before describing a capability as implemented, trace the actual path through these questions:

1. Is there a typed contract or artifact for this use?
2. Is there a producer that creates it from the stated inputs?
3. Is the result persisted with version and provenance where the workflow needs them?
4. Does an orchestration bridge pass it to the intended consumer?
5. Does that consumer use it to change or limit the relevant decision?
6. Is the behavior verified, including a counterexample that distinguishes success from a nearby failure?
7. Can the intended reviewer or user inspect the limitation and basis, or is the surface explicitly out of scope?

The project maintains failure and repair patterns for incomplete paths, authority leaks, time/version mistakes, weak negative tests, and incomplete set denominators in the [failure and repair register](../reference/policy-design-case-failure-patterns.md). Name a missing link directly. A contract, producer, unit test, or UI control by itself does not complete the chain.

## Institutional decisions stay with their owners

PolicyOS can model obligations and resources, compare alternatives, identify unresolved requirements, or present a costed refusal. An external institution still owns its legal interpretations, delegated powers, budget decisions, eligibility determinations, service delivery, and public acts. The product can record and verify the evidence those acts emit, then limit its own dependent claims if that evidence changes or is absent.

Authentication establishes an actor's configured identity. Route authorization permits a specified API action. Neither establishes that a policy claim is admissible or that an actor has institutional authority to sign it. See the [security model](security-model.md) and the ratified [custody boundary](../system-design-decisions/policyos-identity-and-custody-boundary.md).

## Verification and release claims

Use checks according to the property being claimed. From `policy-engine/`, the repository documents these entry points:

- `python3 -m tools.cli workspace doctor` checks the local workspace.
- `python3 -m tools.cli workspace verify --backend-only` checks the selected backend gate.
- `uv run polisyos-tools architecture guardrails check` checks architecture guardrails.
- `uv run --extra runtime --extra ml polisyos-tools runtime check-runtime-api-contract` checks the runtime API contract.

These commands do not establish that all providers or institutions are available, that an external source grants use rights, that an experiment identifies real-world effects, or that a deployment is safe and authorized for a particular organization. Record the actual command, revision, inputs, result, and limitations for any assertion that depends on a run. A successful code check is evidence for the property it checked, not for every downstream capability.

For an end-to-end claim, follow the [documented predictive-calibration route](end-to-end-data-flow.md) as one bounded example. Its stated scope and source pin apply to that route only. For an inventory of source and surface boundaries, use the [architecture explanation](architecture.md) and recheck the exact source version before carrying its claims forward.
