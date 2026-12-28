# Runs API

Related explanation: [Architecture](../../explanation/architecture.md).

Freshness: 2026-12-17
Owner: `@runtime-owners`
Source of truth: `src/polisyos/runtime/http/routes/runs.py`, `src/polisyos/runtime/http/routes/human_decisions.py`, `src/polisyos/runtime/http/resource_binding.py`, `src/polisyos/runtime/http/dependencies.py`, `src/polisyos/runtime/http/services/human_decision_contracts.py`, `src/polisyos/runtime/http/routes/analysis.py`, `src/polisyos/runtime/http/services/attractors.py`, `src/polisyos/foundry/analysis/attractors.py`, and `schemas/runtime_api_v1.openapi.json`
Source pin: Generated contract blocks bind the committed OpenAPI snapshot and owning API code by SHA-256.
Validation:

- `uv run pytest -q tests/unit/runtime/http/test_runs_api.py tests/unit/runtime/http/test_timeline_api.py tests/unit/runtime/http/test_runtime_api_authz.py`
- `uv run pytest -q tests/unit/runtime/http/test_lineage_routes.py tests/unit/runtime/http/test_temporal_routes.py`
- `uv run pytest -q tests/integration/runtime_quality/test_generic_n4_child_profile_set_served.py`
- `PYTHONPATH=src:. uv run --extra runtime --extra ml python tools/ops_runners/runtime/check_runtime_api_contract.py`

The documentation gate checks the generated schema against the selected sources. Runtime behavior and deployment readiness require separate checks.

The runs surface provides scoped operational views over Runtime executions and
protected candidate-experiment actions. Every run-specific endpoint enforces
tenant access.
Read access, response status, or a persisted diagnostic does not establish a
causal effect, producer authority, or publication permission; the endpoint
sections identify candidate-only projections and their typed limits.

## Endpoint Summary

This is a selected summary of the operations detailed on this page, not an
exhaustive route inventory. See the committed OpenAPI snapshot and the router
for the complete schema-described and route-only surfaces.

| Method | Path                                           | Response body                   | Notes                                                                  |
| ------ | ---------------------------------------------- | ------------------------------- | ---------------------------------------------------------------------- |
| `GET`  | `/api/v1/runs`                                 | `RunsListResponse`              | Cursor pagination with `limit`, `cursor`, `status`, `from_ts`, `to_ts` |
| `POST` | `/api/v1/runs/batch`                           | `RunsBatchResponse`             | Bulk read helper for dashboards and operator tools                     |
| `GET`  | `/api/v1/runs/{run_id}`                        | `RunDetailsResponse`            | Full details for a single run                                          |
| `GET`  | `/api/v1/runs/{run_id}/timeline`               | `RunTimelineResponse`           | Timeline events and summary                                            |
| `GET`  | `/api/v1/runs/{run_id}/nodes`                  | `RunNodesResponse`              | Node execution records                                                 |
| `GET`  | `/api/v1/runs/{run_id}/lineage`                | `RunLineageResponse`            | Artifact lineage graph                                                 |
| `GET`  | `/api/v1/runs/{run_id}/quantities`             | `RunQuantitiesResponse`         | QuantityValue coverage for decision and telemetry numbers              |
| `GET`  | `/api/v1/runs/{run_id}/fabric-decision-data`   | `FabricDecisionDataResponse`    | Fabric trust envelope over decision-bearing quantities                 |
| `GET`  | `/api/v1/runs/{run_id}/agents`                 | `AgentPipelineResponse`         | Agent attempts, steps, scoring                                         |
| `GET`  | `/api/v1/runs/{run_id}/evidence-context`       | `RunEvidenceContextResponse`    | Evidence bundle and context resolution                                 |
| `GET`  | `/api/v1/runs/{run_id}/paper`                  | `RunPaperPacket`                | Replay-pinned run paper and selected artifact refs                     |
| `GET`  | `/api/v1/runs/{run_id}/workflow`               | `RunWorkflowResponse`           | Workflow/DAG view                                                      |
| `GET`  | `/api/v1/runs/{run_id}/authority-values`       | `RunAuthorityProjection`        | Selected, scoped scientific diagnostics and authority statuses            |
| `GET`  | `/api/v1/runs/{run_id}/human-decision-gate` | `HumanDecisionGateResponse` | `RUNS_REVIEW`; `source_kind` query selector |
| `GET`  | `/api/v1/runs/{run_id}/human-decision-evidence/{artifact_id}/content` | Exact artifact bytes | `RUNS_REVIEW`; `artifact_id` path selector and exposure header |
| `GET`  | `/api/v1/runs/{run_id}/candidate-acquisition-experiment` | `CandidateExperimentRouteProjection` | Selected candidate policy and replay pins; no execution permission |
| `POST` | `/api/v1/runs/{run_id}/candidate-acquisition-experiment/{route_id}/decision-request` | `AcquisitionDecisionRequestResponse` | Prepare a signed decision; does not enqueue or execute |
| `POST` | `/api/v1/runs/{run_id}/candidate-acquisition-experiment/{route_id}/execute` | `AcquisitionExecutionResponse` | Queue an exact protected request, or read back its verified completed job |
| `POST` | `/api/v1/runs/{run_id}/predictive-calibration` | `PredictiveCalibrationResponse` | Run-bound candidate diagnostic; appends a selected CAS ref event       |
| `GET`  | `/api/v1/runs/{run_id}/predictive-calibration` | `PredictiveCalibrationResponse` | Reopens the latest appended diagnostic and recomputes S10              |
| `GET`  | `/api/v1/runs/live`                            | `text/event-stream`             | Route-only, schema-hidden global live stream                           |
| `GET`  | `/api/v1/runs/{run_id}/live`                   | `text/event-stream`             | Route-only, schema-hidden per-run live stream                          |

Common status codes for committed endpoints: `200`, `201`, `400`, `401`, `403`, `404`, `409`, `422`, `500`.

Validation anchors:

- `tests/unit/runtime/http/test_runs_api.py`
- `tests/unit/runtime/http/test_human_decision_control_run_binding.py`
- `tests/integration/runtime_quality/test_generic_n4_child_profile_set_served.py`
- `tests/unit/runtime/http/test_timeline_api.py`
- `tests/unit/runtime/http/test_core_only_runs_api.py`
- `tests/unit/runtime/http/test_runtime_api_authz.py`
- `tests/unit/runtime/http/test_lineage_routes.py`
- `tests/unit/runtime/http/test_temporal_routes.py`
- `tests/property/runtime/http/test_access_invariants_properties.py`

## Selected run diagnostics

`GET /api/v1/runs/{run_id}/authority-values` returns the run's authority
inventory and any diagnostics whose selected evidence still resolves for the
authenticated reader. A completed binary TMLE diagnostic may add
`sensitivity_diagnostic`, including the recomputed `risk_ratio`, `e_value`,
and exact manifest-profile references for its source, method and completion
records. The reader ties the two selected workflow attempts to the sealed Core
journal. If a required profile or the journal is withdrawn, the response omits
the diagnostic and continues to report the inventory with its applicable
statuses. The diagnostic carries `diagnostic_candidate_only` authority purpose.

## Selected design workspace

An authenticated development Runtime with scoped artifacts can load a profile
from `POLISYOS_RUNTIME_DESIGN_WORKSPACE_PROFILE`. The profile selects the scope,
run and exact eligible case artifacts. A reviewer opens the selected case at
`GET /api/v1/runs/{run_id}/design-workspace` through the case-inspection gate.
The response distinguishes missing, mixed and complete inputs, carries the
versioned composition rule, and identifies the source of the available action
and its limits. The authority inventory retains its existing format.

The profile may appoint exact identity subjects in `executor_subjects`.
An appointed user with `runs.view` can open the same scoped candidate in
`GET /api/v1/runs/{run_id}/design-workspace-executor` or the Dashboard case view.
The executor response carries the exact manifest and available evidence
references, the candidate effect, the stop condition and the next observation.
With incomplete inputs it permits only a request for authorized review.
Release stays held for authorized review in every state. The reviewer endpoint
and case inspection continue to require `runs.review`.

## Selected attractor basin maps

`GET /api/v1/analysis/{analysis_id}/basin/{basin_id}` reads the exact
persisted parent analysis and uses its recorded basin reference and manifest
profile. The caller needs access to both artifacts. A missing, unrelated or
foreign parent cannot select the basin, even when another analysis uses the
same logical analysis ID or reports the same estimates.

## Detached continuation branches

`GET /api/v1/analysis/{analysis_id}/branch/{branch_id}` selects the persisted
continuation branch by its CAS `branch_id` and enforces access to that branch
and its manifest profile. The legacy URL requires an `analysis_id` segment
and accepts it as caller context even if it does not identify a saved analysis.
The response retains the optional logical `analysis_id` stored on the branch.

The read audit names the branch as its resource and records the context
under `requested_analysis_id` with `analysis_relationship_status` set to
`not_established`. The branch read establishes access to the selected branch
artifact. A verified parent association would require a producer-owned
relationship.

## Feedback attractor analysis

`POST /api/v1/analysis/attractors` and `POST /api/v1/analysis/lyapunov` accept
a persisted `feedback_result_ref`. When the solve records an exact Jacobian
profile, Runtime resolves its complete trace, solver prefix, and configuration
under the caller's artifact scope. Foundry replays the recorded probes at the
final solver candidate in the configured variable order and checks the
diagnostic that supplies local stability.

The optional `feedback_jacobian_diagnostics_ref` must identify the same
artifact and manifest profile as the solve's diagnostic. A mismatched or
unavailable selected diagnostic returns `400 attractor_analysis_invalid`.
If the solve records no profile-bound diagnostic and the request omits that
field, local stability is `unknown`.

The persisted analysis manifest records the selected solve, diagnostic,
traces, configuration, and base-state references used for stability.
`GET /api/v1/analysis/{analysis_id}` reopens that analysis result. The
stability result describes the selected model candidate and probe point.

## Human-decision gate and evidence reads

Both routes require `runs.review` in the authenticated tenant and cell. Issuing
an exposure session and delivering evidence also require the configured
human-decision creation permission, normally `runs.human_decisions.create`.
Gate authorization binds `run_id` and the required `source_kind`
(`agent_action_authority` or `production_approval`). Evidence authorization binds
`run_id` and `artifact_id`. The `X-PolicyOS-Human-Decision-Exposure` header names
the custody-signed session for the requesting principal.

A completed authenticated natural-language Control run may be requested by its
Control `R_...` `run_id` even when the index stores its terminal Core owner under
a separate `control-...` id. The server verifies the unique completed
`natural_language_run` job and authenticated tenant/cell scope, then binds its
Control id, job, indexed Core id, and exact manifest reference. After
authorization, the handler reopens this relationship; tenant, cell, job, Core
owner, or manifest drift is refused. The original Control id stays in the gate
request/response, gate audit selector, exposure lookup, and authorization
selector; only the indexed-owner read uses the Core id. Direct Core ids retain
their existing behavior.

The gate returns `HumanDecisionGateResponse` with status, reasons, reason codes,
source, and exposure projection. A missing producer returns `producer_missing`;
`operational_authority` remains false. The gate may request an exposure session
through its existing service, while recording a decision remains a separate
permission- and step-up-protected operation. Evidence returns exact verified
artifact bytes in the manifest-selected media type with `Cache-Control:
no-store`, `Content-Encoding: identity`, an exact-CAS `ETag`,
`X-Content-Type-Options: nosniff`, and the exposure-session response header.
Its exposure audit receipt completes only after the exact terminal body frame is
accepted.

<!-- BEGIN POLICYOS GENERATED: human-decision-gate-schema -->
### Human-decision gate response contract

This is a reviewer projection. The committed Runtime OpenAPI snapshot defines the response and every schema it references.

| Response property | Value |
| --- | --- |
| Contract | policyos.runtime.human_decision_gate.v1 |
| Purpose | review_projection |
| Audience | ["reviewer","expert","machine"] |
| Tenant field | tenant_id |
| Values of `status` | ["invalid_source","artifact_missing","producer_missing","revalidation_required","blocked","available"] |
| Provenance fields | ["source_kind","source_ref","run_id","verifier_epoch"] |
| Resolution time field | resolved_at |
| Fixed value of `operational_authority` | false |

- OpenAPI snapshot SHA-256 `bb28755387f01289606a93c173345f08965e08c6bea7a5ad78add6c1a56b686c`.
- Response and referenced components SHA-256 `c02aae1ecaaf681822fe97b561228d8b848985b074bea6e9bc9683a501a8449e`.
- Owning model SHA-256 `521084897fe23670567c19427e83203d098a113a6cf4346fab3566be52ac604e`. Route owner SHA-256 `841a4e6a0b2d83d05e8f828a3e6c3b967ccac6d8c0cbc7509dc10d5849c5581d`.

Regenerate these blocks with `uv run --offline python -m tools.quality.validation.check_docs_accuracy --write-contract-docs --repo-root .`.

??? example "OpenAPI response and referenced components"

    ```json
    {
      "referenced_components": {
        "FiveRightsRequirement": {
          "additionalProperties": false,
          "description": "Required S7 five-rights dimensions for a human decision request.",
          "properties": {
            "right_decision": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Right Decision",
              "type": "string"
            },
            "right_format_channel": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Right Format Channel",
              "type": "string"
            },
            "right_information": {
              "maxLength": 500,
              "minLength": 1,
              "title": "Right Information",
              "type": "string"
            },
            "right_person": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Right Person",
              "type": "string"
            },
            "right_time": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Right Time",
              "type": "string"
            },
            "schema_version": {
              "default": "policyos.policy_design_case.layer2_s7_delegation.v1",
              "minLength": 1,
              "title": "Schema Version",
              "type": "string"
            }
          },
          "required": [
            "right_decision",
            "right_person",
            "right_information",
            "right_format_channel",
            "right_time"
          ],
          "title": "FiveRightsRequirement",
          "type": "object"
        },
        "HumanDecisionAllowedDecision": {
          "additionalProperties": false,
          "description": "One signed offered action and the server-admitted decision modes.",
          "properties": {
            "action": {
              "enum": [
                "request_evidence",
                "approve",
                "reject",
                "revise_scope",
                "escalate"
              ],
              "title": "Action",
              "type": "string"
            },
            "decision_modes": {
              "items": {
                "enum": [
                  "ordinary",
                  "override",
                  "blocking"
                ],
                "type": "string"
              },
              "maxItems": 2,
              "minItems": 1,
              "title": "Decision Modes",
              "type": "array"
            }
          },
          "required": [
            "action",
            "decision_modes"
          ],
          "title": "HumanDecisionAllowedDecision",
          "type": "object"
        },
        "HumanDecisionContestabilitySurface": {
          "additionalProperties": false,
          "description": "Case/source-bound internal appeal navigation; never an appeal outcome.",
          "properties": {
            "case_id": {
              "maxLength": 200,
              "minLength": 1,
              "title": "Case Id",
              "type": "string"
            },
            "href": {
              "maxLength": 1000,
              "minLength": 1,
              "title": "Href",
              "type": "string"
            },
            "source_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Source Ref",
              "type": "string"
            }
          },
          "required": [
            "case_id",
            "source_ref",
            "href"
          ],
          "title": "HumanDecisionContestabilitySurface",
          "type": "object"
        },
        "HumanDecisionExposureSurface": {
          "additionalProperties": false,
          "description": "Exact evidence-session and completed-delivery projection.",
          "properties": {
            "channel": {
              "anyOf": [
                {
                  "maxLength": 160,
                  "minLength": 1,
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Channel"
            },
            "completed_artifact_digests": {
              "items": {
                "pattern": "^sha256:[0-9a-f]{64}$",
                "type": "string"
              },
              "title": "Completed Artifact Digests",
              "type": "array"
            },
            "exposure_session_ref": {
              "anyOf": [
                {
                  "pattern": "^sha256:[0-9a-f]{64}$",
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Exposure Session Ref"
            },
            "renderer_id": {
              "anyOf": [
                {
                  "maxLength": 240,
                  "minLength": 1,
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Renderer Id"
            },
            "renderer_version": {
              "anyOf": [
                {
                  "maxLength": 80,
                  "minLength": 1,
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Renderer Version"
            },
            "representation": {
              "anyOf": [
                {
                  "enum": [
                    "full",
                    "redacted",
                    "truncated"
                  ],
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Representation"
            },
            "required_artifact_digests": {
              "items": {
                "pattern": "^sha256:[0-9a-f]{64}$",
                "type": "string"
              },
              "title": "Required Artifact Digests",
              "type": "array"
            }
          },
          "required": [
            "required_artifact_digests",
            "completed_artifact_digests"
          ],
          "title": "HumanDecisionExposureSurface",
          "type": "object"
        },
        "HumanDecisionFiveRightsBinding": {
          "additionalProperties": false,
          "description": "Typed signed inputs used to reconcile the five rights without prose parsing.",
          "properties": {
            "decision_class_id": {
              "maxLength": 120,
              "minLength": 1,
              "title": "Decision Class Id",
              "type": "string"
            },
            "decision_rights_matrix_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Decision Rights Matrix Ref",
              "type": "string"
            },
            "required_channel": {
              "enum": [
                "reviewer_console",
                "governed_review"
              ],
              "title": "Required Channel",
              "type": "string"
            },
            "required_information_refs": {
              "default": [],
              "items": {
                "minLength": 1,
                "type": "string"
              },
              "maxItems": 20,
              "title": "Required Information Refs",
              "type": "array"
            },
            "required_representation": {
              "const": "full",
              "title": "Required Representation",
              "type": "string"
            },
            "required_role": {
              "enum": [
                "principal",
                "mandate_owner",
                "legal_approver",
                "budget_owner",
                "data_steward",
                "affected_person_representative",
                "domain_expert",
                "governance_board",
                "policy_design_governance_reviewer",
                "technical_reviewer"
              ],
              "title": "Required Role",
              "type": "string"
            },
            "schema_version": {
              "default": "policyos.policy_design_case.layer2_s7_delegation.v2",
              "minLength": 1,
              "title": "Schema Version",
              "type": "string"
            },
            "time_rule": {
              "const": "intersection_of_signed_validity_intervals_pre_action",
              "title": "Time Rule",
              "type": "string"
            }
          },
          "required": [
            "decision_class_id",
            "decision_rights_matrix_ref",
            "required_role",
            "required_channel",
            "required_representation",
            "time_rule"
          ],
          "title": "HumanDecisionFiveRightsBinding",
          "type": "object"
        },
        "HumanDecisionFramingRevisionReferenceSurface": {
          "additionalProperties": false,
          "description": "Manifest-bound framing revision reference safe for the public projection.",
          "properties": {
            "artifact_id": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Artifact Id",
              "type": "string"
            },
            "kind": {
              "const": "runtime.quality.problem_framing_revision",
              "title": "Kind",
              "type": "string"
            },
            "manifest_profile_sha256": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Manifest Profile Sha256",
              "type": "string"
            },
            "media_type": {
              "const": "application/json",
              "title": "Media Type",
              "type": "string"
            }
          },
          "required": [
            "artifact_id",
            "kind",
            "media_type",
            "manifest_profile_sha256"
          ],
          "title": "HumanDecisionFramingRevisionReferenceSurface",
          "type": "object"
        },
        "HumanDecisionGateReason": {
          "additionalProperties": false,
          "description": "One surfaced, typed reason contributing to a gate status.",
          "properties": {
            "code": {
              "maxLength": 160,
              "minLength": 1,
              "title": "Code",
              "type": "string"
            },
            "message": {
              "maxLength": 500,
              "minLength": 1,
              "title": "Message",
              "type": "string"
            },
            "status": {
              "enum": [
                "invalid_source",
                "artifact_missing",
                "producer_missing",
                "revalidation_required",
                "blocked",
                "available"
              ],
              "title": "Status",
              "type": "string"
            }
          },
          "required": [
            "code",
            "message",
            "status"
          ],
          "title": "HumanDecisionGateReason",
          "type": "object"
        },
        "HumanDecisionMandateSurface": {
          "additionalProperties": false,
          "description": "Mandate-owner envelope shown before any decision action.",
          "properties": {
            "action_kind": {
              "maxLength": 120,
              "pattern": "^[a-z][a-z0-9_.:-]*$",
              "title": "Action Kind",
              "type": "string"
            },
            "mandate_owner_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Mandate Owner Ref",
              "type": "string"
            },
            "mandate_record_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Mandate Record Ref",
              "type": "string"
            },
            "operation_id": {
              "maxLength": 200,
              "minLength": 1,
              "title": "Operation Id",
              "type": "string"
            },
            "valid_from": {
              "format": "date-time",
              "title": "Valid From",
              "type": "string"
            },
            "valid_until": {
              "format": "date-time",
              "title": "Valid Until",
              "type": "string"
            }
          },
          "required": [
            "mandate_record_ref",
            "mandate_owner_ref",
            "operation_id",
            "action_kind",
            "valid_from",
            "valid_until"
          ],
          "title": "HumanDecisionMandateSurface",
          "type": "object"
        },
        "HumanDecisionPA2ReplaySelector": {
          "additionalProperties": false,
          "description": "Verified selector arm for one S7 delegation decision.",
          "properties": {
            "action_kind": {
              "maxLength": 120,
              "pattern": "^[a-z][a-z0-9_.:-]*$",
              "title": "Action Kind",
              "type": "string"
            },
            "basis_digest": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Basis Digest",
              "type": "string"
            },
            "basis_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Basis Ref",
              "type": "string"
            },
            "decision_request_digest": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Decision Request Digest",
              "type": "string"
            },
            "decision_request_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Decision Request Ref",
              "type": "string"
            },
            "exposure_session_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Exposure Session Ref",
              "type": "string"
            },
            "operational_authority": {
              "const": false,
              "default": false,
              "title": "Operational Authority",
              "type": "boolean"
            },
            "presentation_contract_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Presentation Contract Ref",
              "type": "string"
            },
            "principal_binding_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Principal Binding Ref",
              "type": "string"
            },
            "reviewer_separation_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Reviewer Separation Ref",
              "type": "string"
            },
            "source_kind": {
              "const": "agent_action_authority",
              "title": "Source Kind",
              "type": "string"
            },
            "source_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Source Ref",
              "type": "string"
            }
          },
          "required": [
            "source_ref",
            "decision_request_ref",
            "decision_request_digest",
            "basis_ref",
            "basis_digest",
            "principal_binding_ref",
            "reviewer_separation_ref",
            "presentation_contract_ref",
            "exposure_session_ref",
            "source_kind",
            "action_kind"
          ],
          "title": "HumanDecisionPA2ReplaySelector",
          "type": "object"
        },
        "HumanDecisionProductionReplaySelector": {
          "additionalProperties": false,
          "description": "Verified selector arm for one production-basis decision.",
          "properties": {
            "basis_digest": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Basis Digest",
              "type": "string"
            },
            "basis_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Basis Ref",
              "type": "string"
            },
            "decision_request_digest": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Decision Request Digest",
              "type": "string"
            },
            "decision_request_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Decision Request Ref",
              "type": "string"
            },
            "exposure_session_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Exposure Session Ref",
              "type": "string"
            },
            "operational_authority": {
              "const": false,
              "default": false,
              "title": "Operational Authority",
              "type": "boolean"
            },
            "presentation_contract_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Presentation Contract Ref",
              "type": "string"
            },
            "principal_binding_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Principal Binding Ref",
              "type": "string"
            },
            "reviewer_separation_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Reviewer Separation Ref",
              "type": "string"
            },
            "source_kind": {
              "const": "production_approval",
              "title": "Source Kind",
              "type": "string"
            },
            "source_ref": {
              "pattern": "^sha256:[0-9a-f]{64}$",
              "title": "Source Ref",
              "type": "string"
            }
          },
          "required": [
            "source_ref",
            "decision_request_ref",
            "decision_request_digest",
            "basis_ref",
            "basis_digest",
            "principal_binding_ref",
            "reviewer_separation_ref",
            "presentation_contract_ref",
            "exposure_session_ref",
            "source_kind"
          ],
          "title": "HumanDecisionProductionReplaySelector",
          "type": "object"
        },
        "HumanDecisionRequestSurface": {
          "additionalProperties": false,
          "description": "Signed request fields required to understand the offered action.",
          "properties": {
            "available_actions": {
              "items": {
                "enum": [
                  "request_evidence",
                  "approve",
                  "reject",
                  "revise_scope",
                  "escalate"
                ],
                "type": "string"
              },
              "title": "Available Actions",
              "type": "array"
            },
            "case_id": {
              "maxLength": 200,
              "minLength": 1,
              "title": "Case Id",
              "type": "string"
            },
            "decidable_until": {
              "anyOf": [
                {
                  "format": "date-time",
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Decidable Until"
            },
            "decision_due_at": {
              "anyOf": [
                {
                  "format": "date-time",
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Decision Due At"
            },
            "decision_rights_matrix_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Decision Rights Matrix Ref",
              "type": "string"
            },
            "delegation_contract_ref": {
              "maxLength": 300,
              "minLength": 1,
              "title": "Delegation Contract Ref",
              "type": "string"
            },
            "five_rights_binding": {
              "$ref": "#/components/schemas/HumanDecisionFiveRightsBinding"
            },
            "five_rights_requirements": {
              "$ref": "#/components/schemas/FiveRightsRequirement"
            },
            "framing_frame_id": {
              "anyOf": [
                {
                  "maxLength": 120,
                  "minLength": 1,
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Framing Frame Id"
            },
            "framing_revision_ref": {
              "anyOf": [
                {
                  "$ref": "#/components/schemas/HumanDecisionFramingRevisionReferenceSurface"
                },
                {
                  "type": "null"
                }
              ]
            },
            "framing_scope_ref": {
              "anyOf": [
                {
                  "pattern": "^sha256:[0-9a-f]{64}$",
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ],
              "title": "Framing Scope Ref"
            },
            "requested_at": {
              "format": "date-time",
              "title": "Requested At",
              "type": "string"
            },
            "required_role": {
              "enum": [
                "principal",
                "mandate_owner",
                "legal_approver",
                "budget_owner",
                "data_steward",
                "affected_person_representative",
                "domain_expert",
                "governance_board",
                "policy_design_governance_reviewer",
                "technical_reviewer"
              ],
              "title": "Required Role",
              "type": "string"
            }
          },
          "required": [
            "case_id",
            "delegation_contract_ref",
            "decision_rights_matrix_ref",
            "required_role",
            "available_actions",
            "requested_at",
            "five_rights_requirements",
            "five_rights_binding"
          ],
          "title": "HumanDecisionRequestSurface",
          "type": "object"
        },
        "HumanDecisionSubmissionSurface": {
          "additionalProperties": false,
          "description": "Non-authoritative verified selectors plus offered mutation shapes.",
          "properties": {
            "allowed_decisions": {
              "items": {
                "$ref": "#/components/schemas/HumanDecisionAllowedDecision"
              },
              "maxItems": 5,
              "minItems": 1,
              "title": "Allowed Decisions",
              "type": "array"
            },
            "operational_authority": {
              "const": false,
              "default": false,
              "title": "Operational Authority",
              "type": "boolean"
            },
            "selector": {
              "discriminator": {
                "mapping": {
                  "agent_action_authority": "#/components/schemas/HumanDecisionPA2ReplaySelector",
                  "production_approval": "#/components/schemas/HumanDecisionProductionReplaySelector"
                },
                "propertyName": "source_kind"
              },
              "oneOf": [
                {
                  "$ref": "#/components/schemas/HumanDecisionPA2ReplaySelector"
                },
                {
                  "$ref": "#/components/schemas/HumanDecisionProductionReplaySelector"
                }
              ],
              "title": "Selector"
            }
          },
          "required": [
            "selector",
            "allowed_decisions"
          ],
          "title": "HumanDecisionSubmissionSurface",
          "type": "object"
        }
      },
      "route": {
        "component": "HumanDecisionGateResponse",
        "media_type": "application/json",
        "method": "GET",
        "path": "/api/v1/runs/{run_id}/human-decision-gate",
        "response_status": "200"
      },
      "schema": {
        "additionalProperties": false,
        "description": "REVIEWER/EXPERT/MACHINE projection of one freshly resolved gate.",
        "properties": {
          "contestability": {
            "anyOf": [
              {
                "$ref": "#/components/schemas/HumanDecisionContestabilitySurface"
              },
              {
                "type": "null"
              }
            ]
          },
          "continuation": {
            "anyOf": [
              {
                "discriminator": {
                  "mapping": {
                    "agent_action_authority": "#/components/schemas/HumanDecisionPA2ReplaySelector",
                    "production_approval": "#/components/schemas/HumanDecisionProductionReplaySelector"
                  },
                  "propertyName": "source_kind"
                },
                "oneOf": [
                  {
                    "$ref": "#/components/schemas/HumanDecisionPA2ReplaySelector"
                  },
                  {
                    "$ref": "#/components/schemas/HumanDecisionProductionReplaySelector"
                  }
                ]
              },
              {
                "type": "null"
              }
            ],
            "title": "Continuation"
          },
          "decision_request": {
            "anyOf": [
              {
                "$ref": "#/components/schemas/HumanDecisionRequestSurface"
              },
              {
                "type": "null"
              }
            ]
          },
          "decision_request_digest": {
            "anyOf": [
              {
                "pattern": "^sha256:[0-9a-f]{64}$",
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "title": "Decision Request Digest"
          },
          "decision_request_ref": {
            "anyOf": [
              {
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "title": "Decision Request Ref"
          },
          "exposure": {
            "$ref": "#/components/schemas/HumanDecisionExposureSurface"
          },
          "governed_action_key": {
            "anyOf": [
              {
                "pattern": "^sha256:[0-9a-f]{64}$",
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "title": "Governed Action Key"
          },
          "mandate": {
            "anyOf": [
              {
                "$ref": "#/components/schemas/HumanDecisionMandateSurface"
              },
              {
                "type": "null"
              }
            ]
          },
          "operational_authority": {
            "const": false,
            "title": "Operational Authority",
            "type": "boolean"
          },
          "reason_codes": {
            "items": {
              "minLength": 1,
              "type": "string"
            },
            "title": "Reason Codes",
            "type": "array"
          },
          "reasons": {
            "items": {
              "$ref": "#/components/schemas/HumanDecisionGateReason"
            },
            "title": "Reasons",
            "type": "array"
          },
          "resolved_at": {
            "format": "date-time",
            "title": "Resolved At",
            "type": "string"
          },
          "run_id": {
            "minLength": 1,
            "title": "Run Id",
            "type": "string"
          },
          "source_kind": {
            "enum": [
              "agent_action_authority",
              "production_approval"
            ],
            "title": "Source Kind",
            "type": "string"
          },
          "source_ref": {
            "anyOf": [
              {
                "pattern": "^sha256:[0-9a-f]{64}$",
                "type": "string"
              },
              {
                "type": "null"
              }
            ],
            "title": "Source Ref"
          },
          "status": {
            "enum": [
              "invalid_source",
              "artifact_missing",
              "producer_missing",
              "revalidation_required",
              "blocked",
              "available"
            ],
            "title": "Status",
            "type": "string"
          },
          "submission": {
            "anyOf": [
              {
                "$ref": "#/components/schemas/HumanDecisionSubmissionSurface"
              },
              {
                "type": "null"
              }
            ]
          },
          "tenant_id": {
            "minLength": 1,
            "title": "Tenant Id",
            "type": "string"
          },
          "verifier_epoch": {
            "minLength": 1,
            "title": "Verifier Epoch",
            "type": "string"
          }
        },
        "required": [
          "status",
          "reasons",
          "reason_codes",
          "source_kind",
          "tenant_id",
          "run_id",
          "decision_request_ref",
          "exposure",
          "resolved_at",
          "verifier_epoch",
          "operational_authority"
        ],
        "title": "HumanDecisionGateResponse",
        "type": "object",
        "x-policyos": {
          "audience": [
            "reviewer",
            "expert",
            "machine"
          ],
          "authority": "operational_authority",
          "contract": "policyos.runtime.human_decision_gate.v1",
          "decision_status": "status",
          "provenance": [
            "source_kind",
            "source_ref",
            "run_id",
            "verifier_epoch"
          ],
          "purpose": "review_projection",
          "resolution_time": "resolved_at",
          "tenant": "tenant_id"
        }
      }
    }
    ```
<!-- END POLICYOS GENERATED: human-decision-gate-schema -->

## `GET /api/v1/runs/{run_id}/candidate-acquisition-experiment`

Read the current bounded candidate-experiment route with `RUNS_REVIEW` in the
authenticated tenant/cell scope. The source reader reopens the completed signed
request, compiler-selected source and selected policy; stale or unavailable
sources refuse rather than returning a fabricated route. This experimental
surface is read-only and does not fetch data or enqueue work.

The response carries the source request hash, candidate digest and complete
selected artifact refs needed by a subsequent action request. Monetary cost,
information value and action authority remain `not_established`, and
`publication_authority` remains false. The original scheduler rejection remains
visible; choosing a bounded experiment does not establish positive VOI.

For a later action, `replay_pins.predecessor_terminal_ref` carries the full selected
reference of the preceding verified terminal. It is omitted before the first
action, preserving existing first-action payloads and hashes. Echo the returned
pins unchanged; stale, missing or foreign predecessor views require a fresh
review. A new action cannot skip a generation or overtake a pending action.

An exact pending or completed retry retains its original request, decision and
receipt profile. A completed retry can return the original job after later
actions exist; it does not acquire data or run N5 again. Historical decision
replay alone is not a current execution permit.

`current_action` projects the owner-verified current head, acquisition job state
and full selected receipt reference. It defaults to `unknown` when no action is
established. A terminal contributes `new`, `retained` or `blocked` evaluation
disposition only while its history head equals the current head. A newer pending
action cannot borrow a prior terminal or evaluation; a blocked terminal exposes
its blocker and no selected evaluation. Receipt completion and job state remain
separate facts. Regenerate strict clients together with this additive response.

A physically completed reentry can have an unestablished evaluation basis. Its
action status stays `completed` and its terminal outcome stays
`candidate_reentry_completed`, while `evaluation_disposition` is `blocked`,
`selected_evaluation` is null, and `blocker_reason` carries the verified basis
reason codes. Completion does not establish evaluation or publication authority.

The same current action may include `candidate_n5_result`. It binds the saved
numerical trajectories and declared units to the selected result, reentry and
terminal manifest profiles. `configuration_use` and `implementation_currentness`
remain `not_established`. The result is for API display only. Its denied uses
include N5 retention, claim authority and publication. The field is omitted
when the current action has no supported numerical observation. Failure to
reopen selected bytes or a changed current head requires revalidation.

If the current action ends with `candidate_experiment_input_change_not_established`,
`prior_candidate_n5_result` may expose the earlier candidate observation. Its
`prior_action_ref` and `prior_action_generation` identify the verified action
that produced the nested `n5_result`. The current action remains blocked and
has no current `candidate_n5_result` or selected evaluation. The earlier result
keeps its display-only limits. The projection establishes neither numerical
input equivalence nor reuse. The reader reopens the selected prior result and
checks that the blocking action is still current.

Transport permission/refusal tests, the typed OpenAPI success example, generated
client drift and the SDK transport control are qualified in LANE-01's existing
working state. Transport fixtures alone do not prove the completed-source reader
or a protected action end to end.

## `POST /api/v1/runs/{run_id}/candidate-acquisition-experiment/{route_id}/decision-request`

Prepare the PA2 decision for an exact candidate route, source and selected
policy. The strict body carries `route_id`, complete `replay_pins`,
`idempotency_key`, and an optional `human_decision_record_ref`. The route requires
`EVIDENCE_ACQUIRE`, request-composite binding under the distinct
`runtime.evidence.acquisition.candidate_experiment` resource kind and
`ACQUISITION_APPROVAL` step-up. A legacy acquisition approval cannot authorize
this different operation.

The canonical admission producer binds the exact body/query, source, operation,
invocation and mandate. The existing human-decision requirement remains in
force. Adding a human record to a previously bound request changes its body
hash; an approval for the earlier body cannot be reused for that changed
request. A configured mandate slot may supply its signed human record while
the caller replays the original unchanged body.

This endpoint prepares a decision only. A later worker must independently
revalidate its current permission, selected phase and active lease before an
effect. Authenticating a historical signed decision establishes its recorded
verdict, not a current permit. Neither outcome prices an unpriced source,
establishes VOI, admits observed data or authorizes publication.

## `POST /api/v1/runs/{run_id}/candidate-acquisition-experiment/{route_id}/execute`

Queue the selected bounded experiment using `CandidateExperimentRouteExecutionRequest`:
`{"request": <the unchanged CandidateExperimentRouteMutationRequest>, "decision_ref": "sha256:…"}`.
The HTTP authorization binds both outer fields under `EVIDENCE_ACQUIRE` and
`ACQUISITION_APPROVAL` step-up. This transport proof is distinct from the original
PA2/DS9 decision, which remains bound to the unchanged inner request. The caller's
subject and tenant/cell must match that decision's authenticated scope.

The verified step-up must remain fresh when the job and head are admitted or a
pending decision is refreshed. Expiry before that admission returns 403 with
`candidate_experiment_step_up_expired_before_admission`. Retry with a fresh
assertion for the same request and a still-current PA2 decision. Prepared custody
artifacts may remain available for recovery without a published job or head.

A new job and requested action head are published atomically. `accepted` pairs
with `requested`; an exact retry may return `completed` with `terminal` only after
the existing job, request and terminal history are verified. Failed or unresolved
effects are not repeated. The worker reopens current authority, phase, source and
lease before effects and independently checks finite physical quota and the
original metered USD cap. Exhausting the last legitimate unit does not require a
second unit to finalize the completed result.

The endpoint provides no publication authority, observed-data admission, positive
VOI or total-cost estimate. A transport test or queue response does not establish
the full source→N5→terminal capability; current qualification and remaining
producer/history work are recorded in the existing E02 working state.

## `POST /api/v1/runs/{run_id}/candidate-acquisition-experiment/{route_id}/terminal-custody`

Settle the retained result of a failed candidate-experiment attempt. In the
original tenant and cell, the authenticated actor who submitted the job must
present current permission and an acquisition step-up for this exact request.
The request binds the run, route, job, failed attempt, pending head, and either
the existing `terminal_ref` or a quota-interrupted first-generation `reentry_ref`.
The selected references include their manifest profiles.

Runtime verifies the retained evidence and reconciles the same attempt's job
failure event, outbox entry, and dead-letter row. The event and outbox must agree
with the job's failure, and the dead-letter row must contain the canonical
projection of that error. Settlement preserves the failed attempt in history
and atomically selects the terminal and advances any eligible evaluation
frontier. The response identifies the job, selected `terminal_ref`, and
`frontier_revision`.

Use the scoped candidate-experiment GET to read the selected terminal. A settled
quota-interrupted reentry keeps a blocked evaluation disposition. The approval
covers historical custody of retained evidence. New acquisition, N5 execution,
and publication require their own authority.

## `GET /api/v1/runs`

List runs visible to the current tenant scope.

- Query parameters:
  - `limit`: page size, default `50`, max `200`
  - `cursor`: opaque pagination cursor
  - `q`: optional free-text run search
  - `status`: optional status filter
  - `from_ts`: lower bound timestamp
  - `to_ts`: upper bound timestamp
- Response body: `RunsListResponse`
  - `runs`: array of `RunSummary`
  - `page`: `CursorPage`
  - `meta`: `ApiMeta`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs?limit=25&status=completed"
```

```bash
http GET :8000/api/v1/runs \
  "Authorization:Bearer $TOKEN" \
  limit==25 status==completed
```

## `POST /api/v1/runs/batch`

Return many `RunDetails` envelopes in one request so clients can avoid N+1 fetch loops.

- Request body: `RunsBatchRequest`
  - `run_ids`: ordered list of run identifiers
- Response body: `RunsBatchResponse`
  - `runs`: ordered list of `RunDetails`
  - `meta`: `ApiMeta`
- Link relations:
  - response emits `rel="collection"` for `/api/v1/runs`

```bash
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  "http://localhost:8000/api/v1/runs/batch" \
  -d '{"run_ids":["R_core_api_001","R_core_api_002"]}'
```

```bash
http POST :8000/api/v1/runs/batch \
  "Authorization:Bearer $TOKEN" \
  run_ids:='["R_core_api_001","R_core_api_002"]'
```

## `GET /api/v1/runs/{run_id}`

Return the full `RunDetailsResponse` payload for a single run.

- Path parameters:
  - `run_id`: runtime run identifier
- Response body: `RunDetailsResponse`
  - `run`: `RunDetails`
  - `meta`: `ApiMeta`

For a current direct Core run, Runtime can complete an existing finalize
journal after it verifies the selected run owner, cell and review permission.
It reuses the persisted workflow receipt and returns the selected report after
the terminal record is durable. This replay does not dispatch a workflow
node. Index discovery and dated reads leave pending finalization untouched.

`run.generic_cycle_simulation` is present when the run persisted a generic cycle
simulation projection. It exposes the exact source, profile-family, complete
N4-derived child-profile-set, N5 input/execution, and result references that the
read path could resolve and bind from the run's persisted history. Each child
binding carries its source result and atom references, semantic selection key,
context-job ref, selected profile ref, and an explicit historical-binding
status. The source-bound child-profile roster is independent of whether the
recursive root is complete or pending; per-child execution state remains
in `recursive_cycle_checkpoint` and the N5 observations. A sibling failure remains visible in `recursive_cycle_checkpoint`; it does not erase an independently replayed successful sibling observation.

This projection is candidate-only: `authority_purpose` is
`cycle_input_candidate_only`, `publication_authority` is `false`, and
`currentness_status` is `not_established`. An N5 result is exposed as an N8
conditional value only after the persisted request binding, result, and value
port are replayed together. It does not establish world currentness, external
truth, or publication authority. When persisted lineage cannot be resolved,
the response carries a typed `not_established` status and limitation code; a
field marker or profile self-label does not establish the join.

An explicitly enabled contract-testing runtime may also expose a persisted
`credal_source_attempt_ref` when the actual N4 producer terminates without a
CredalReference. That record keeps `credal_source_status` and
`currentness_status` at `not_established`, carries no CredalReference or edge
body, and is not produced by default. A fresh read reopens the attempt, N4
source, selected context, and profile. It replays a configured profile family
when the terminal source has one; a source that produced no child family has no
family ref, while the N4 manifest and parent context/profile are still
revalidated. Failed replay remains a typed limitation and never becomes an
estimate or confidence claim.
The server-only setting is accepted only under the `dev` execution profile.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID \
  "Authorization:Bearer $TOKEN"
```

## `GET /api/v1/runs/{run_id}/timeline`

Inspect the chronological run event stream captured by the runtime timeline builder.

- Response body: `RunTimelineResponse`
  - `timeline`: `RunTimelineView`
  - `meta`: `ApiMeta`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/timeline"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID/timeline \
  "Authorization:Bearer $TOKEN"
```

## `GET /api/v1/runs/{run_id}/nodes`

Return per-node execution records for the run. `observed_duration_ms` gives
the selected measurement, including zero. A null value expresses unavailable
timing. Node Debug uses the same record and observation.

- Response body: `RunNodesResponse`
  - `run_id`
  - `source_kind`
  - `nodes`: array of `RunNodeRecord`
  - `notes`: optional limitation codes. When the workflow report is genuinely absent, the nodes
    are a timeline fallback and `notes` contains `workflow_report_missing_or_unavailable`. A
    present malformed report still returns the typed canonical-profile refusal. Older servers may
    omit `notes`; that leaves fallback status unreported.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/nodes"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID/nodes \
  "Authorization:Bearer $TOKEN"
```

## `GET /api/v1/runs/{run_id}/lineage`

Build an artifact lineage graph rooted at the run's artifacts.
Persisted root ArtifactRefs pass through with their selected manifest profiles. Legacy
profile-less refs remain unqualified; the root_artifact_id filter is an ID-only unqualified override.
The response includes root_artifact_refs in addition to the compatibility ID list.

- Query parameters:
  - `root_artifact_id`: optional repeated artifact root filter
  - `max_depth`: optional depth cap, `1..256`
  - `max_nodes`: optional node cap, `1..20000`
- Response body: `RunLineageResponse`
  - `lineage`: `ArtifactLineageView`
  - `run_id`
  - `meta`
- Special error:
  - `400 lineage_roots_missing` when the run has no lineage roots after filtering

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/lineage?max_depth=3&max_nodes=250"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID/lineage \
  "Authorization:Bearer $TOKEN" \
  max_depth==3 max_nodes==250
```

## `GET /api/v1/runs/{run_id}/quantities`

Return a class-aware inventory of numeric values discovered in the run.

- Response body: `RunQuantitiesResponse`
  - `quantities`: `QuantityValue[]`
  - `coverage`: traced/untraced and decision/telemetry counts
  - `entries`: field-level coverage rows

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/quantities"
```

## `GET /api/v1/runs/{run_id}/fabric-decision-data`

Return Fabric trust envelopes for decision-bearing quantities. Each item carries
source contract, quality, lineage, access, temporal, replay, and typed gap state.

- Response body: `FabricDecisionDataResponse`
  - `decision_data`: `FabricDecisionData[]`
  - `coverage`: decision-data coverage and naked-decision-value count
  - `temporal_scope`: echoed when a temporal cursor is requested

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/fabric-decision-data?branch=main"
```

## `GET /api/v1/runs/{run_id}/agents`

Return the agent pipeline view for the run, including attempts and step-level traces.

The performance summary reports elapsed milliseconds and thresholds by
phase. Compare `measured_sample_count` with `sample_count` to determine timing
coverage. Complete observations supply the phase duration and overage when
applicable. A measured subtotal can establish an over-budget status before
measurement is complete.

The retrieval phase field `observed_duration_ms` carries the selected duration
in milliseconds. Agent steps expose separately bound `observed_duration_ms`
and `provider_latency_ms`. A recorded legacy `latency_ms` can appear on older
stored steps. Attempt cards show the observed activity span when paired step
timestamps are available. Use the persisted run start and finish for elapsed
run time.

- Response body: `AgentPipelineResponse`
  - `pipeline`: `AgentPipelineView`
  - `meta`
- Cost event rows preserve `reported`, `estimated`, `reuse`, and `unknown` origins with
  producer event identity and settlement status. Unknown amounts remain null; the aggregate
  `cost_usd` is null when any included event has unknown or unsettled cost. Reported and
  estimated totals remain separately available, and token-price estimates are heuristic.
- Producer model and logical-route identity are pinned by the configured pre-dispatch intent;
  response-declared labels do not rebind served event identity or estimate basis.
- Compiler/preflight and model-variant events appear in distinct steps. Identical event IDs
  across persisted sources count once; a conflicting payload for the same ID is refused.
- These rows reflect local producer settlement and do not assert an external invoice or provider
  billing receipt.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/agents"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID/agents \
  "Authorization:Bearer $TOKEN"
```

## `GET /api/v1/runs/{run_id}/evidence-context`

Return the evidence context assembled for the run.

- Response body: `RunEvidenceContextResponse`
  - `context`: `RunEvidenceContextView`
  - `meta`
- `data_snapshot_ref` and `data_view_request_ref` retain complete selected artifact refs, including
  manifest-profile digests when present. The request ref is returned only when the exact selected
  snapshot manifest has one unique profile-bound `data_view_request_ref` edge that resolves to a
  supported JSON request artifact. Missing, ambiguous, or stale lineage is surfaced in `warnings`;
  the endpoint never reconstructs request context from an artifact ID alone.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/evidence-context"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID/evidence-context \
  "Authorization:Bearer $TOKEN"
```

## `GET /api/v1/runs/{run_id}/paper`

Return one replay-pinned `RunPaperPacket` for the run.

- Each `artifact_links[].artifact_ref` retains `manifest_profile_sha256` when the producer
  supplied a selected manifest view.
- The matching `href` carries that exact profile in the `manifest_profile_sha256` query. A
  profile-less legacy ref remains unqualified and gets an ID-only href; it does not claim a
  selected manifest profile.
- Run Report and Case Workspace preserve the full ref identity when rendering same-content refs
  with distinct profiles.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/paper"
```

## `GET /api/v1/runs/{run_id}/workflow`

Return workflow graph metadata suitable for DAG or orchestration UIs.

Each node's `observed_duration_ms` is the selected measurement in milliseconds.
An observed zero is valid. A null value means the selected report and timeline
did not establish a duration. The legacy integer `duration_ms` has a zero
fallback. Readers of older v1 responses can encounter an absent
`observed_duration_ms`. For reports with incomplete timing or dependencies,
`critical_path_duration_ms` is null. This graph metric reports the longest
observed dependency path. Use the run start and finish to compute elapsed run time.

During workflow execution, Runtime can bind the internal policy-status
promotion port to an admitted, authenticated workflow job when promotion is
configured. The port checks the live tenant, cell, actor, and attempt before
submitting a promotion request to the Runtime writer.

- Response body: `RunWorkflowResponse`
  - `workflow`: `RunWorkflowView`
  - `meta`

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/workflow"
```

```bash
http GET :8000/api/v1/runs/$RUN_ID/workflow \
  "Authorization:Bearer $TOKEN"
```

## Live Streams

The runtime also exposes server-sent event streams from `routes/runs.py`.
These are current runtime routes, but they are deliberately excluded from the
committed OpenAPI snapshot and generated clients with `include_in_schema=False`.
They are operator affordances, not a versioned SDK contract.

An admitted HTTP live stream holds one concurrency slot in its tenant and
endpoint bucket for the full request. Normal completion, task cancellation
before or during delivery, and stream-open failure each release the slot.

### `GET /api/v1/runs/live`

Global live stream of run status snapshots.

- Response media type: `text/event-stream`
- Response header: `X-SSE-Flow-Control`
- Event type: `snapshot`
- Payload highlights:
  - `status_counts`
  - `runs[]`
  - `page`
  - `generated_at`

```bash
curl -N -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/live"
```

### `GET /api/v1/runs/{run_id}/live`

Per-run live stream with timeline, agent, governance, and decision-validity summaries.

- Response media type: `text/event-stream`
- Response header: `X-SSE-Flow-Control`
- Event type: `snapshot`
- Payload highlights:
  - `status`
  - `timeline_events`
  - `agent_attempts`
  - `governance_issues`
  - `decision_validity_status`
  - `terminal`

```bash
curl -N -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/v1/runs/$RUN_ID/live"
```

Timeline events expose the complete typed artifact refs already emitted by the
trace producer in addition to the legacy ID lists. Temporal lineage filtering
uses those refs, so same-ID sibling profiles are not interchangeable. Older
profile-less run roots remain explicitly limited; the reader's current default
view is not retroactive producer attestation.

## Predictive calibration

The committed generated OpenAPI snapshot and both generated TypeScript
operation-type surfaces list `GET` and `POST`
`/api/v1/runs/{run_id}/predictive-calibration`. Their predictive-calibration
association DTO shape has not yet been regenerated for the v4 fields, so a
strict generated client may reject this candidate response until the canonical
generator pass lands. The route implementation is in
`src/polisyos/runtime/http/routes/runs.py`; this operation pair is schema
described, not one of the schema-hidden live streams.

The Runtime producer and result reader share the canonical empirical calibration
evidence type. Python code can import `EmpiricalCalibrationEvidence` and the
`PREDICTIVE_ESTIMAND` identifier from `polisyos.calibration`. The selected CAS
evidence retains its recorded schema and predictive-only scope.

`POST` accepts an explicit `intent_id`, selected refs for the run's candidate
source and observed snapshot, model, policy, and calibration rule, a contiguous
train/holdout split, distinct caller-declared temporal roles, a threshold,
method parameters, and a seed. It requires the existing
`runs.feedback.evaluate` action permission bound to the exact owned run, then
checks that the authenticated tenant and cell match the run. The service
resolves the completed control job and exact Core manifest; requires the
candidate source in the resolved candidate projection and the other selected
inputs as exact full-profile run roots; reopens each selected CAS profile;
runs ForecastOwner; persists the empirical calibration bridge and limited S10
candidate projection; and appends a versioned association-ref event. Earlier
associations are not rewritten. Success returns `201`; unresolved or
inadmissible selected inputs return `422`. A selected source or profile that
fails the canonical EMP-01 owner binding also returns `422` before event or
operation-intent publication. Fresh `GET` replay under a missing or wrong app
source returns `409`.

A purpose-scoped SQL intent row serializes identical
authenticated-principal/run/intent requests across app instances sharing the
database. Its body digest binds selected refs and the run profile. A completed
same-body retry resolves the stored association; a changed body conflicts;
pending and recovery states fail closed. Event publication and row completion
share a database transaction. Abrupt process loss can leave a pending row for
manual reconciliation; this does not establish external exactly-once
execution. Events predating principal-scope capture are not replayed under a
new owner and return `predictive_calibration_legacy_intent_scope_unverifiable`.
SQLite cross-process checks are authored but unrun; PostgreSQL behavior is
unverified.

`GET` requires the existing `runs.review` action permission bound to the exact
owned run. It reads the latest association ref from the event log, verifies
the payload hash, reopens the CAS association and evidence, checks the current
run binding, and recomputes S10 before returning it. No event yields `404`;
a mismatched event, selected profile, payload hash, or recomputed projection
yields `409`.

The response distinguishes observed holdout hit rate from nominal confidence
metadata and carries refs to the backtest report, empirical evidence, and
forecasting uncertainty bundle. It remains limited with
`authority_scope=predictive_only`; issuer, source-time currentness, population
scope, and counterfactual credibility remain `not_established`. It is not a
causal effect, recommendation, promotion, or publication authorization.

Both POST production and GET replay execute under the immutable
`CatalogServingSourcePaths` selected by that app's `ControlPlaneService`. The
same composition-root source is used when a fresh app reopens a selected
EMP-01 profile; a missing source context or a source that cannot reopen the
canonical Data Forge owner projection returns a typed refusal. The selected
profile path never falls back to a source inferred from the installed module
location. Profileless legacy candidates continue through the existing limited
path and make no Data Forge profile claim.

For a profile-bound POST and its fresh GET, the route resolves the exact
owner-issued active source projection through the configured Data Forge source
and applies the current `ValueDataProfile` producer's one-row-per-unit-period
and single-dataset rules. A valid CAS profile assembled from multiple rows for
one unit-period is refused when the serving producer cannot emit that shape;
the generic row calculation alone does not authorize the aggregation. An
explicit `CatalogServingSourceSelection` may choose a fixed local snapshot, but
its selection status remains candidate-only and does not establish source
currentness. Missing or wrong source context and incompatible selected profile
shape on `POST` return typed `422` refusals before the predictive-calibration
event or operation-intent record is written. Missing or wrong source context
on a fresh `GET` returns typed `409`. Existing profileless requests retain
their limited behavior.

The v3 S10 projection also carries `outcome_binding_status`, `limitation_refs`,
`authority_boundary`, and `may_not_use_for`. When the selected N4 target-to-observed
metric relation remains not established, S10 stays `blocked`; the owner boundary
and purpose denials are persisted and compared with a fresh full typed projection
on GET. A legacy v2 N4 association without that projection returns HTTP 409
`predictive_calibration_association_invalid`. Its stored artifact and event are
not rewritten or retroactively upgraded. This limited response does not equate
the variable, metric id, and observed column or confer causal or policy-selection
authority.

The v3 response adds fields under the existing `/api/v1` endpoint. Older generated clients use strict response DTOs and may reject these additions; regenerate or update those clients before consuming the updated response. The normal app/container root enables this candidate diagnostic surface; setting
`allow_candidate_run_predictive_calibration_surface=False` disables both
operations before producer execution. The setting grants no route permission
and is separate from artifact-preview diagnostics.

At this source pin, the OpenAPI snapshot and generated operation types include
both methods in `packages/runtime-api-client/types.ts` and
`apps/runtime-dashboard/src/api/types.ts`. The package transport helper in
`packages/runtime-api-client/canonicalRuntimeApiClient.ts` exposes GET; the
dashboard hook in
`apps/runtime-dashboard/src/api/hooks/useRunPredictiveCalibration.ts` uses
typed `openapi-fetch` for both methods. The route-level semantic test is
`tests/unit/runtime/http/test_control_service_di.py::test_predictive_calibration_post_event_reopen_get_and_exact_intent_retry`;
profile-boundary probes are in
`tests/unit/runtime/http/test_predictive_calibration_profile_boundary.py`.
This page records source inspection only: the OpenAPI generator, those tests,
SQLite cross-process tests, and PostgreSQL behavior were not run during this
documentation refresh. E02 remains unfinished.

A served acquisition re-entry using receipt schema v3 appends a continued `GenerationCycleRun` and records its N6/N9 result in the run-details acquisition history. For same-candidate re-entry, the typed history binds the prior and selected N4/N5 refs, preserves the profile selection identity with separate prior/current profile content hashes, and requires the exact selected target baseline to change. Current occurrences and fronts are projected from the continued run. The history remains candidate-only and does not confer publication authority. Historical v1/v2 re-entry receipts remain readable without this projection.

## Selected profile status in quantity and fabric views

`GET /api/v1/runs/{run_id}/quantities` and
`GET /api/v1/runs/{run_id}/fabric-decision-data` resolve the run's exact
`decision_packet_ref` before projecting source-contract or quantity data. The
Core reader checks a present raw manifest profile against the same selected
bytes; malformed declarations and declared-profile mismatches return HTTP `409`
with a typed `canon_profile_*` refusal. If a guarded filesystem CAS read of
those bytes or the typed manifest times out while waiting, the Runtime can make
one retry for the same profile and current tenant/cell. The reader still
compares the raw and typed selections before serving the result. Quantity
inventory reports `canon_read_status` for this read. When the final authority
payload write loses its acknowledgement, Runtime can continue only after the
registered CAS proves the stored payload, exact envelope and event links. This
readback issues no second write. An absent profile is refused by default. Only explicit candidate-only compatibility
reads return `profile_absent_unqualified_candidate`; this does not establish historical
eligibility or producer attestation.
The current acquisition-route projection v1.1 reports `world_growth` from the
selected route's reverified owner receipt. `not_established` means no current
selected outcome receipt has established a result; `admitted_observation_delta`
is null. `no_growth` requires a current typed zero-delta receipt bound to the
active selected epoch, its original admission and attempt, and the route's
tenant, cell, run and source job; its delta is 0. `admitted_delta` requires the
current positive admission receipt and reports its positive delta. In the
canonical DS15 criterion, that positive outcome is named `grew`; the transport
literal `admitted_delta` is its wire representation, not a distinct semantic
state. Decision-request and accepted-job responses remain `not_established`
because those stages have not measured the owner outcome. A recovered selected
zero receipt terminates as quarantined without re-entry. These candidate-level
observations describe selected membership only; they do not establish legal
approval, publication authority, or whole-model closure.

A Native mutation resolves the exact route ID against the current compiled
inputs, supplier and quote. Its history fold verifies the quotes competing for
that leaf, including already paid inputs and current quotes. The Native list
view verifies the full set of leaves.

The POST responses from `/api/v1/runs/{run_id}/acquisition-routes/{route_id}/decision-request`
and `/execute` also now return `world_growth="not_established"`. Their previous
v1 response models defaulted this field to `no_growth` before any owner outcome
was measured. This literal change is breaking for v1 clients that enumerate the
old value. Update both response decoders to accept `not_established`; when reading
legacy `no_growth` from an older server, treat it as unknown unless a selected,
verified zero-delta receipt is available. Coordinate this response change with
all consumers before deployment; the GET projection's v1.1 migration does not
make either POST response additive.

The v1.1 projection versions the explicit tri-state and nullable delta. The
dashboard continues to read v1.0 packets: pending `no_growth` (with or without
a zero default) is presented as `not_established`, because the older wire shape
did not bind that value to a measured zero receipt. Positive v1.0
`admitted_delta` remains a positive selected outcome. New server responses use
v1.1; generated OpenAPI and dashboard types are regenerated from the frozen
source after the source review.
