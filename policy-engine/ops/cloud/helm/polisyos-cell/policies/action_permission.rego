package polisyos.authz.action_permission

import rego.v1

default allow := false

default action_request := false

default principal_projection_request := false

default deployment_service_read_request := false

default service_read_allow := false

# This set is a policy projection of RuntimePermission. The Python parity gate
# evaluates this rule and requires exact equality with the server enum.
permission_vocabulary := {
	"analysis.execute",
	"artifacts.batch.read",
	"artifacts.render",
	"artifacts.temporary_read",
	"control.support_status.view",
	"dashboard.view",
	"decisions.validity.publish",
	"evidence.acquire",
	"evidence.discover",
	"evidence.preview",
	"evidence.promotions.approve",
	"evidence.promotions.reject",
	"evidence.resolve",
	"evidence.review",
	"evidence.sae.analyze",
	"evidence.view",
	"fabric.impact.analyze",
	"fabric.quality.read",
	"fabric.trust.read",
	"jobs.cancel",
	"knowledge.search",
	"knowledge.trigger",
	"knowledge.view",
	"lineage.batch.read",
	"mobility.analyze",
	"mode.analyst",
	"organization.emergency_revoke",
	"organization.onboard",
	"organization.operator_trial",
	"organization.transfer",
	"platform.admin",
	"platform.view",
	"public_counterexamples.participate",
	"runs.batch.read",
	"runs.feedback.evaluate",
	"runs.human_decisions.create",
	"runs.launch",
	"runs.production_approval.create",
	"runs.reissue",
	"runs.review",
	"runs.view",
	"scenarios.create",
	"sources.registered_sql.admit",
	"sources.registered_sql.register",
	"sources.registered_sql.withdraw",
}

binding_authority_vocabulary := {
	"candidate",
	"content_resolved_unscoped",
	"ownership_verified",
	"request_bound",
	"tenant_collection",
}

authorization_source_vocabulary := {
	"canonical_role_permissions",
	"deployment_service_principal",
	"organization_appointment",
}

deployment_only_permissions := {
	"artifacts.temporary_read",
	"control.support_status.view",
	"jobs.cancel",
	"public_counterexamples.participate",
	"sources.registered_sql.admit",
	"sources.registered_sql.register",
	"sources.registered_sql.withdraw",
}

unsafe_methods := {"POST", "PUT", "PATCH", "DELETE"}

candidate_terminal_custody_resource_class := "runtime.evidence.acquisition.candidate_experiment.terminal_custody"
model_revision_terminal_custody_resource_class := "runtime.evidence.acquisition.model_revision_terminal_custody"
pre_admission_recovery_resource_class := "runtime.control_pre_admission_attempt.recovery"
observation_resource_class := "runtime.observation_lifecycle"
observation_path_prefix := "/api/v1/control/observation-lifecycle"
observation_plan_path := sprintf("%s/[a-zA-Z0-9][a-zA-Z0-9._:-]{0,95}", [observation_path_prefix])

# Read and mutation routes share the resource class but have distinct permissions.
observation_path_contracts := {
	"GET": {"permission": "runs.view", "pattern": sprintf("^%s$", [observation_plan_path])},
	"POST": {
		"permission": "runs.launch",
		"pattern": sprintf("^%s/(advance|rechecks|revisions)$", [observation_plan_path]),
	},
}

# Every admitted action-guarded route has one exact permission/resource/authority
# combination. Known values in a novel combination remain denied.
action_contracts := {
	"analysis.execute": {
		"runtime.analysis.attractors": {"tenant_collection"},
		"runtime.analysis.basin_map.candidate": {"candidate"},
		"runtime.analysis.continuation.candidate": {"candidate"},
		"runtime.analysis.lyapunov": {"tenant_collection"},
	},
	"artifacts.batch.read": {"runtime.artifact.batch": {"ownership_verified"}},
	"artifacts.render": {
		"runtime.artifact.bureaucratic_render": {"ownership_verified"},
		"runtime.artifact_bureaucratic_draft": {"ownership_verified"},
	},
	"control.support_status.view": {"runtime.control_job.support_status": {"tenant_collection"}},
	"decisions.validity.publish": {
		"runtime.decision_validity.epoch_batch": {"request_bound"},
		"runtime.decision_validity.event": {"request_bound"},
	},
	"evidence.acquire": {
		"runtime.evidence.acquisition": {"request_bound"},
		"runtime.evidence.acquisition.candidate_experiment": {"request_bound"},
		"runtime.fabric.private_source.materialize": {"request_bound"},
		candidate_terminal_custody_resource_class: {"request_bound"},
		model_revision_terminal_custody_resource_class: {"request_bound"},
	},
	"evidence.discover": {
		"runtime.capability_discovery.search": {"tenant_collection"},
		"runtime.evidence.discover": {"request_bound"},
		"runtime.evidence.source_search": {"tenant_collection"},
		"runtime.fabric.private_source.discover": {"request_bound"},
	},
	"evidence.preview": {"runtime.evidence.preview": {"request_bound"}},
	"evidence.promotions.approve": {"runtime.evidence.promotion.approve": {"content_resolved_unscoped"}},
	"evidence.promotions.reject": {"runtime.evidence.promotion.reject": {"content_resolved_unscoped"}},
	"evidence.resolve": {
		"runtime.evidence.resolve": {"request_bound"},
		"runtime.fabric.holder_compute.compare_to_target": {"request_bound"},
		"runtime.fabric.holder_compute.receive": {"request_bound"},
		"runtime.run.normative_evidence": {"ownership_verified"},
	},
	"evidence.sae.analyze": {"runtime.evidence.sae_causal_frontier": {"request_bound"}},
	"fabric.impact.analyze": {"runtime.fabric.impact": {"ownership_verified", "request_bound"}},
	"fabric.quality.read": {"runtime.fabric.quality_batch": {"ownership_verified"}},
	"fabric.trust.read": {"runtime.fabric.trust_batch": {"ownership_verified"}},
	"jobs.cancel": {"runtime.control_job.cancel": {"ownership_verified"}},
	"knowledge.search": {"runtime.lex_workspace.search": {"tenant_collection"}},
	"knowledge.trigger": {"runtime.lex_workspace.trigger": {"tenant_collection"}},
	"lineage.batch.read": {"runtime.lineage.batch": {"ownership_verified"}},
	"mobility.analyze": {
		"runtime.mobility_bounds": {"tenant_collection"},
		"runtime.mobility_estimate": {"tenant_collection"},
	},
	"organization.emergency_revoke": {"runtime.organization.members.emergency_revoke": {"tenant_collection"}},
	"organization.onboard": {
		"runtime.organization.onboarding.create": {"tenant_collection"},
		"runtime.organization.onboarding.read": {"tenant_collection"},
	},
	"organization.operator_trial": {
		"runtime.organization.operator_trial.create": {"tenant_collection"},
		"runtime.organization.operator_trial.read": {"tenant_collection"},
	},
	"organization.transfer": {"runtime.organization.ownership.transfer": {"tenant_collection"}},
	"platform.admin": {"runtime.run.public_verification_record": {"ownership_verified"}},
	"public_counterexamples.participate": {
		"runtime.public_counterexample.read": {"tenant_collection"},
		"runtime.public_counterexample.submit": {"request_bound"},
	},
	"runs.batch.read": {"runtime.run.batch": {"ownership_verified"}},
	"runs.feedback.evaluate": {
		"runtime.run.feedback_evaluation": {"ownership_verified"},
		"runtime.run.predictive_calibration": {"ownership_verified"},
	},
	"runs.human_decisions.create": {"runtime.run.human_decision": {"ownership_verified"}},
	"runs.launch": {
		"runtime.control.capabilities": {"tenant_collection"},
		"runtime.control_job.pause": {"ownership_verified"},
		"runtime.control_job.resume": {"ownership_verified"},
		"runtime.control_pre_admission_attempt.recovery": {"tenant_collection"},
		"runtime.control.llm_profiles": {"tenant_collection"},
		"runtime.evidence.candidate_experiment.reuse": {"request_bound"},
		"runtime.evidence.context_candidate.create": {"tenant_collection"},
		"runtime.evidence.model_input.use": {"request_bound"},
		"runtime.evidence.model_input.use.terminal_custody": {"request_bound"},
		observation_resource_class: {"tenant_collection"},
		"runtime.policy_revision.edit": {"tenant_collection"},
		"runtime.run_collection": {"tenant_collection"},
		"runtime.run_collection.nl": {"tenant_collection"},
		"runtime.run_collection.nl_framing": {"tenant_collection"},
	},
	"runs.production_approval.create": {"runtime.run.production_approval": {"ownership_verified"}},
	"runs.reissue": {"runtime.run.reissue": {"ownership_verified"}},
	"runs.view": {
		"runtime.artifact.policy_view": {"ownership_verified"},
		"runtime.control_job.status": {"ownership_verified"},
		observation_resource_class: {"tenant_collection"},
		"runtime.policy_revision.read": {"tenant_collection"},
		"runtime.run.design_workspace_executor": {"ownership_verified"},
		"runtime.run_collection.nl_framing.read": {"tenant_collection"},
	},
	"runs.review": {
		"runtime.acquisition_route": {"tenant_collection"},
		"runtime.case_inspection": {"tenant_collection"},
		"runtime.evidence.context_candidate.read": {"tenant_collection"},
		"runtime.evidence.policy_target.local_read": {"tenant_collection"},
		"runtime.evidence.source_claim.read": {"tenant_collection"},
		"runtime.governed_projection.confidence_ledger_risk_spend": {"tenant_collection"},
		"runtime.governed_projection.depth_n_cycle_board": {"tenant_collection"},
		"runtime.run.epoch_staleness": {"ownership_verified"},
		"runtime.run.predictive_calibration": {"ownership_verified"},
		"runtime.run.human_decision_evidence": {"ownership_verified"},
		"runtime.run.human_decision_gate": {"ownership_verified"},
		"runtime.run.human_decision_positions": {"ownership_verified"},
		"runtime.run.human_decision_record": {"ownership_verified"},
		"runtime.run.human_decision_recovery": {"ownership_verified"},
		"runtime.run.human_decision_review_effectiveness": {"ownership_verified"},
		"runtime.run.method_execution_selection": {"ownership_verified"},
		"runtime.run.method_metrics": {"ownership_verified"},
		"runtime.run.model_input_use_result": {"ownership_verified"},
		"runtime.run_paper": {"tenant_collection"},
	},
	"scenarios.create": {"runtime.run.scenario.candidate": {"candidate", "ownership_verified"}},
	"sources.registered_sql.admit": {"runtime.registered_sql.materialization": {"request_bound"}},
	"sources.registered_sql.register": {"runtime.registered_sql.registration": {"request_bound"}},
	"sources.registered_sql.withdraw": {"runtime.registered_sql.withdrawal": {"request_bound"}},
}

# These exact server routes need a path match in both directions. A different
# resource cannot authorize one of these paths, and the resource cannot travel
# to another path or method. Dynamic segments are single route parameters.
protected_resource_paths := {
	"runtime.control.capabilities": {
		"method": "GET",
		"patterns": {"^/api/v1/control/capabilities$"},
	},
	"runtime.control.llm_profiles": {
		"method": "GET",
		"patterns": {"^/api/v1/control/llm/profiles$"},
	},
	pre_admission_recovery_resource_class: {
		"method": "GET",
		"patterns": {
			"^/api/v1/control/admission-attempts/by-idempotency-key$",
			"^/api/v1/control/admission-attempts/[^/]+$",
		},
	},
	"runtime.run_collection.nl_framing": {
		"method": "POST",
		"patterns": {
			"^/api/v1/control/runs/nl/framing$",
			"^/api/v1/control/runs/nl/framing/proposal$",
			"^/api/v1/control/runs/nl/framing/answer$",
		},
	},
	"runtime.run_collection.nl_framing.read": {
		"method": "GET",
		"patterns": {"^/api/v1/control/runs/nl/framing/[^/]+$"},
	},
	"runtime.public_counterexample.read": {
		"method": "GET",
		"patterns": {"^/api/v1/public-decisions/counterexamples$"},
	},
	"runtime.public_counterexample.submit": {
		"method": "POST",
		"patterns": {"^/api/v1/public-decisions/counterexamples$"},
	},
	candidate_terminal_custody_resource_class: {
		"method": "POST",
		"patterns": {"^/api/v1/runs/[^/]+/candidate-acquisition-experiment/[^/]+/terminal-custody$"},
	},
	model_revision_terminal_custody_resource_class: {
		"method": "POST",
		"patterns": {"^/api/v1/runs/[^/]+/acquisition-routes/[^/]+/terminal-custody$"},
	},
	"runtime.artifact.policy_view": {
		"method": "GET",
		"patterns": {"^/api/v1/artifacts/sha256:[0-9a-f]{64}/policy-view$"},
	},
	"runtime.control_job.cancel": {
		"method": "POST",
		"patterns": {"^/api/v1/control/jobs/[^/]+/cancel$"},
	},
	"runtime.control_job.pause": {
		"method": "POST",
		"patterns": {"^/api/v1/control/jobs/[^/]+/pause$"},
	},
	"runtime.control_job.resume": {
		"method": "POST",
		"patterns": {"^/api/v1/control/jobs/[^/]+/resume$"},
	},
	"runtime.control_job.support_status": {
		"method": "GET",
		"patterns": {"^/api/v1/control/jobs/[^/]+/support-status$"},
	},
	"runtime.control_job.status": {
		"method": "GET",
		"patterns": {"^/api/v1/control/jobs/[^/]+$"},
	},
	"runtime.policy_revision.read": {
		"method": "GET",
		"patterns": {"^/api/v1/control/policy-revisions/[a-zA-Z0-9][a-zA-Z0-9._:-]{0,159}(/branches)?$"},
	},
	"runtime.policy_revision.edit": {
		"method": "POST",
		"patterns": {"^/api/v1/control/policy-revisions/[a-zA-Z0-9][a-zA-Z0-9._:-]{0,159}/(preview|confirm|branches|offline-grants)$"},
	},
	"runtime.evidence.acquisition.candidate_experiment": {
		"method": "POST",
		"patterns": {
			"^/api/v1/runs/[^/]+/candidate-acquisition-experiment/[^/]+/decision-request$",
			"^/api/v1/runs/[^/]+/candidate-acquisition-experiment/[^/]+/execute$",
		},
	},
	"runtime.evidence.candidate_experiment.reuse": {
		"method": "POST",
		"patterns": {
			"^/api/v1/runs/[^/]+/candidate-acquisition-experiment/[^/]+/reuse/decision-request$",
			"^/api/v1/runs/[^/]+/candidate-acquisition-experiment/[^/]+/reuse/execute$",
		},
	},
	"runtime.evidence.model_input.use": {
		"method": "POST",
		"patterns": {
			"^/api/v1/runs/[^/]+/model-input-use/decision-request$",
			"^/api/v1/runs/[^/]+/model-input-use/execute$",
		},
	},
	"runtime.evidence.model_input.use.terminal_custody": {
		"method": "POST",
		"patterns": {"^/api/v1/runs/[^/]+/model-input-use/[^/]+/terminal-custody$"},
	},
	"runtime.fabric.private_source.discover": {
		"method": "POST",
		"patterns": {"^/api/v1/fabric/private-sources/discover$"},
	},
	"runtime.evidence.source_search": {
		"method": "POST",
		"patterns": {"^/api/v1/evidence/source-search$"},
	},
	"runtime.evidence.context_candidate.create": {
		"method": "POST",
		"patterns": {
			"^/api/v1/evidence/context-candidates/[^/]+$",
			"^/api/v1/evidence/context-candidates/[^/]+/proposal$",
			"^/api/v1/evidence/context-candidates/[^/]+/cancel$",
			"^/api/v1/evidence/context-candidates/[^/]+/confirm$",
			"^/api/v1/evidence/context-candidates/[^/]+/source-claim-candidate$",
		},
	},
	"runtime.evidence.context_candidate.read": {
		"method": "GET",
		"patterns": {
			"^/api/v1/evidence/context-candidates/[^/]+$",
			"^/api/v1/evidence/context-candidates/[^/]+/windows$",
		},
	},
	"runtime.evidence.policy_target.local_read": {
		"method": "GET",
		"patterns": {"^/api/v1/evidence/context-candidates/[^/]+/policy-target$"},
	},
	"runtime.evidence.source_claim.read": {
		"method": "GET",
		"patterns": {
			"^/api/v1/evidence/source-claims$",
			"^/api/v1/evidence/source-claims/[^/]+$",
		},
	},
	"runtime.fabric.holder_compute.compare_to_target": {
		"method": "POST",
		"patterns": {"^/api/v1/fabric/holder-compute/compare-to-target$"},
	},
	"runtime.fabric.holder_compute.receive": {
		"method": "POST",
		"patterns": {"^/api/v1/fabric/holder-compute/receive$"},
	},
	"runtime.fabric.private_source.materialize": {
		"method": "POST",
		"patterns": {"^/api/v1/fabric/private-sources/materialize$"},
	},
	"runtime.organization.members.emergency_revoke": {
		"method": "POST",
		"patterns": {"^/api/v1/organization/members/emergency-revoke$"},
	},
	"runtime.organization.onboarding.create": {
		"method": "POST",
		"patterns": {"^/api/v1/organization/onboarding$"},
	},
	"runtime.organization.onboarding.read": {
		"method": "GET",
		"patterns": {"^/api/v1/organization/onboarding$"},
	},
	"runtime.organization.operator_trial.create": {
		"method": "POST",
		"patterns": {"^/api/v1/organization/operator-trials$"},
	},
	"runtime.organization.operator_trial.read": {
		"method": "GET",
		"patterns": {"^/api/v1/organization/operator-trials/[^/]+$"},
	},
	"runtime.organization.ownership.transfer": {
		"method": "POST",
		"patterns": {"^/api/v1/organization/ownership/transfer$"},
	},
	"runtime.registered_sql.materialization": {
		"method": "POST",
		"patterns": {"^/api/v1/control/registered-sql/materializations$"},
	},
	"runtime.registered_sql.registration": {
		"method": "POST",
		"patterns": {"^/api/v1/control/registered-sql/registrations$"},
	},
	"runtime.registered_sql.withdrawal": {
		"method": "POST",
		"patterns": {"^/api/v1/control/registered-sql/withdrawals$"},
	},
	"runtime.run.human_decision": {
		"method": "POST",
		"patterns": {
			"^/api/v1/runs/[^/]+/human-decision-positions$",
			"^/api/v1/runs/[^/]+/human-decisions$",
		},
	},
	"runtime.run.human_decision_positions": {
		"method": "GET",
		"patterns": {"^/api/v1/runs/[^/]+/human-decision-positions$"},
	},
	"runtime.run.human_decision_record": {
		"method": "GET",
		"patterns": {"^/api/v1/runs/[^/]+/human-decisions$"},
	},
	"runtime.run.human_decision_recovery": {
		"method": "POST",
		"patterns": {"^/api/v1/runs/[^/]+/human-decisions/recovery$"},
	},
	"runtime.run.design_workspace_executor": {
		"method": "GET",
		"patterns": {"^/api/v1/runs/[^/]+/design-workspace-executor$"},
	},
	"runtime.run.model_input_use_result": {
		"method": "GET",
		"patterns": {"^/api/v1/runs/[^/]+/model-input-use/[^/]+/n5-result$"},
	},
}

# Deployment-managed service principals never inherit a role-shaped read
# surface. These are the exact GET paths required by the runtime canary after
# launch; the grant still comes from the canonical permission vocabulary.

service_read_contracts := {
	"artifacts.temporary_read": {
		"^/api/v1/auth/me$",
		"^/api/v1/artifacts/sha256:[0-9a-f]{64}/(content|download)$",
	},
	"runs.view": {
		"^/api/v1/runs/[^/]+$",
		"^/api/v1/runs/[^/]+/(agents|lineage|timeline)$",
	},
}

resource_class_vocabulary contains resource_class if {
	some permission in permission_vocabulary
	some resource_class, _authorities in action_contracts[permission]
}

action_request if {
	object.get(input, "action", null) != null
}

action_request if {
	input.request.method in unsafe_methods
}

action_request if {
	protected_request_path
}

principal_projection_request if {
	not action_request
	object.get(input.identity, "authorization_source", "") != ""
}

deployment_service_read_request if {
	principal_projection_request
	authorization_source == "deployment_service_principal"
}

action_object := candidate if {
	candidate := object.get(input, "action", {})
	is_object(candidate)
}

action_object := {} if {
	candidate := object.get(input, "action", {})
	not is_object(candidate)
}

action_permission := object.get(action_object, "permission", "")
resource_class := object.get(input.resource, "class", "")
binding_authority := object.get(input.resource, "binding_authority", "")
authorization_source := object.get(input.identity, "authorization_source", "")
principal_permissions := object.get(input.identity, "permissions", [])

known_action_permission if {
	action_permission in permission_vocabulary
}

known_resource_class if {
	resource_class in resource_class_vocabulary
}

known_binding_authority if {
	binding_authority in binding_authority_vocabulary
}

known_authorization_source if {
	authorization_source in authorization_source_vocabulary
}

principal_permissions_known if {
	is_array(principal_permissions)
	every permission in principal_permissions {
		permission in permission_vocabulary
	}
}

principal_has_permission if {
	is_array(principal_permissions)
	action_permission in principal_permissions
}

action_grant_source_allow if {
	known_authorization_source
	not action_permission in deployment_only_permissions
}

action_grant_source_allow if {
	authorization_source == "deployment_service_principal"
}

service_read_path_allow if {
	input.request.method == "GET"
	is_array(principal_permissions)
	some permission in principal_permissions
	patterns := service_read_contracts[permission]
	some pattern in patterns
	regex.match(pattern, input.request.path)
}

service_read_tenant_binding_allow if {
	identity_tenant := object.get(input.identity, "tenant_id", "")
	identity_tenant != ""
	object.get(input.resource, "tenant_id", "") == identity_tenant
}

service_read_allow if {
	deployment_service_read_request
	principal_permissions_known
	service_read_path_allow
	service_read_tenant_binding_allow
}

action_resource_contract_allow if {
	authorities := action_contracts[action_permission][resource_class]
	binding_authority in authorities
}

resource_kind_matches if {
	input.resource.kind == sprintf("%s.%s", [resource_class, binding_authority])
}

acquisition_get_path if {
	input.request.method == "GET"
	regex.match("^/api/v1/runs/[^/]+/acquisition-routes(/[^/]+)?$", input.request.path)
}

acquisition_mutation_path if {
	input.request.method == "POST"
	regex.match("^/api/v1/runs/[^/]+/acquisition-routes/[^/]+/(decision-request|execute)$", input.request.path)
}

protected_request_path if {
	input.request.path == observation_path_prefix
}

protected_request_path if {
	startswith(input.request.path, concat("/", [observation_path_prefix, ""]))
}

protected_request_path if {
	some _class, contract in protected_resource_paths
	some pattern in contract.patterns
	regex.match(pattern, input.request.path)
}

request_path_resource_allow if {
	not acquisition_get_path
	not acquisition_mutation_path
	not protected_request_path
	resource_class != observation_resource_class
	not resource_class in object.keys(protected_resource_paths)
}

request_path_resource_allow if {
	acquisition_get_path
	resource_class == "runtime.acquisition_route"
}

request_path_resource_allow if {
	acquisition_mutation_path
	resource_class == "runtime.evidence.acquisition"
}

request_path_resource_allow if {
	resource_class == observation_resource_class
	contract := observation_path_contracts[input.request.method]
	action_permission == contract.permission
	regex.match(contract.pattern, input.request.path)
}

request_path_resource_allow if {
	contract := protected_resource_paths[resource_class]
	input.request.method == contract.method
	some pattern in contract.patterns
	regex.match(pattern, input.request.path)
}

tenant_binding_allow if {
	binding_authority in {"ownership_verified", "tenant_collection"}
	identity_tenant := object.get(input.identity, "tenant_id", "")
	identity_tenant != ""
	object.get(input.resource, "tenant_id", "") == identity_tenant
}

tenant_binding_allow if {
	binding_authority in {"content_resolved_unscoped", "request_bound"}
	object.get(input.identity, "tenant_id", "") != ""
	object.get(input.resource, "tenant_id", "") == ""
}

tenant_binding_allow if {
	binding_authority == "candidate"
	object.get(input.identity, "tenant_id", "") != ""
	object.get(input.resource, "tenant_id", "") == ""
}

tenant_binding_allow if {
	binding_authority == "candidate"
	identity_tenant := object.get(input.identity, "tenant_id", "")
	identity_tenant != ""
	object.get(input.resource, "tenant_id", "") == identity_tenant
}

action_audience_allow if {
	resource_class != pre_admission_recovery_resource_class
}

action_audience_allow if {
	resource_class == pre_admission_recovery_resource_class
	authorization_source == "canonical_role_permissions"
	input.identity.principal_type == "user"
	some role in input.identity.roles
	role in {"admin", "analyst"}
}

allow if {
	action_request
	known_action_permission
	known_resource_class
	known_binding_authority
	action_grant_source_allow
	principal_permissions_known
	principal_has_permission
	action_resource_contract_allow
	resource_kind_matches
	request_path_resource_allow
	tenant_binding_allow
	action_audience_allow
}

deny_reasons contains "SERVICE_READ_AUTHORIZATION_SOURCE_DENY" if {
	principal_projection_request
	not deployment_service_read_request
}

deny_reasons contains "SERVICE_READ_PERMISSION_VOCABULARY_INVALID" if {
	deployment_service_read_request
	not principal_permissions_known
}

deny_reasons contains "SERVICE_READ_PERMISSION_DENY" if {
	deployment_service_read_request
	principal_permissions_known
	not service_read_path_allow
}

deny_reasons contains "SERVICE_READ_RESOURCE_TENANT_BINDING_DENY" if {
	deployment_service_read_request
	not service_read_tenant_binding_allow
}

deny_reasons contains "ACTION_AUDIENCE_DENY" if {
	action_request
	not action_audience_allow
}

deny_reasons contains "ACTION_PERMISSION_UNKNOWN" if {
	action_request
	not known_action_permission
}

deny_reasons contains "ACTION_RESOURCE_CLASS_UNKNOWN" if {
	action_request
	not known_resource_class
}

deny_reasons contains "ACTION_BINDING_AUTHORITY_UNKNOWN" if {
	action_request
	not known_binding_authority
}

deny_reasons contains "ACTION_AUTHORIZATION_SOURCE_UNKNOWN" if {
	action_request
	not known_authorization_source
}

deny_reasons contains "ACTION_AUTHORIZATION_SOURCE_DENY" if {
	action_request
	known_authorization_source
	not action_grant_source_allow
}

deny_reasons contains "ACTION_PRINCIPAL_PERMISSION_VOCABULARY_INVALID" if {
	action_request
	not principal_permissions_known
}

deny_reasons contains "ACTION_PERMISSION_DENY" if {
	action_request
	known_action_permission
	not principal_has_permission
}

deny_reasons contains "ACTION_RESOURCE_CONTRACT_DENY" if {
	action_request
	known_action_permission
	known_resource_class
	known_binding_authority
	not action_resource_contract_allow
}

deny_reasons contains "ACTION_RESOURCE_KIND_MISMATCH" if {
	action_request
	known_resource_class
	known_binding_authority
	not resource_kind_matches
}

deny_reasons contains "ACTION_REQUEST_PATH_RESOURCE_MISMATCH" if {
	action_request
	not request_path_resource_allow
}

deny_reasons contains "ACTION_RESOURCE_TENANT_BINDING_DENY" if {
	action_request
	known_binding_authority
	not tenant_binding_allow
}

audit_entry := {
	"policy": "action_permission",
	"decision": allow,
	"principal_projection_request": principal_projection_request,
	"service_read_decision": service_read_allow,
	"permission": action_permission,
	"resource_class": resource_class,
	"binding_authority": binding_authority,
	"authorization_source": authorization_source,
	"deny_reasons": deny_reasons,
}
