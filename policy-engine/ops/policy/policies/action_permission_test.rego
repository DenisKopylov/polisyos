package polisyos.authz.action_permission_test

import data.polisyos.authz.action_permission
import data.polisyos.authz.decision
import rego.v1

runtime_action_input(permission, resource_class, authority, resource_tenant, grants) := runtime_action_input_with_method(
	permission,
	resource_class,
	authority,
	resource_tenant,
	grants,
	"POST",
)

runtime_action_input_with_method(permission, resource_class, authority, resource_tenant, grants, method) := {
	"request": {
		"method": method,
		"path": "/api/v1/runtime-mutation",
	},
	"identity": {
		"tenant_id": "tenant-a",
		"roles": ["analyst"],
		"permissions": grants,
		"authorization_source": "canonical_role_permissions",
	},
	"action": {"permission": permission},
	"resource": {
		"tenant_id": resource_tenant,
		"class": resource_class,
		"binding_authority": authority,
		"kind": sprintf("%s.%s", [resource_class, authority]),
	},
}

runtime_action_input_at(candidate, method, path, source) := object.union(candidate, {
	"request": {"method": method, "path": path},
	"identity": object.union(candidate.identity, {"authorization_source": source}),
	"peer": {"spiffe_id": ""},
})

test_organization_transfer_requires_exact_scope_and_route if {
	permission := "organization.transfer"
	resource := "runtime.organization.ownership.transfer"
	path := "/api/v1/organization/ownership/transfer"
	authorized := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", [permission])
	foreign := runtime_action_input(permission, resource, "tenant_collection", "tenant-b", [permission])
	action_permission.allow with input as runtime_action_input_at(authorized, "POST", path, "canonical_role_permissions")
	not action_permission.allow with input as runtime_action_input_at(authorized, "GET", path, "canonical_role_permissions")
	not action_permission.allow with input as runtime_action_input_at(authorized, "POST", "/api/v1/organization/onboarding", "canonical_role_permissions")
	not action_permission.allow with input as runtime_action_input_at(foreign, "POST", path, "canonical_role_permissions")
}

test_observation_lifecycle_requires_exact_action_route_and_tenant if {
	resource := "runtime.observation_lifecycle"
	source := "canonical_role_permissions"
	prefix := "/api/v1/control/observation-lifecycle"
	path := concat("/", [prefix, "watch-1"])
	reader := runtime_action_input("runs.view", resource, "tenant_collection", "tenant-a", ["runs.view"])
	foreign_reader := runtime_action_input("runs.view", resource, "tenant_collection", "tenant-b", ["runs.view"])
	writer := runtime_action_input("runs.launch", resource, "tenant_collection", "tenant-a", ["runs.view", "runs.launch"])
	foreign_writer := runtime_action_input("runs.launch", resource, "tenant_collection", "tenant-b", ["runs.launch"])
	read_only_writer := object.union(writer, {"identity": reader.identity})
	other_action := runtime_action_input("runs.launch", "runtime.run_collection", "tenant_collection", "tenant-a", ["runs.launch"])

	decision.allow with input as runtime_action_input_at(reader, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(foreign_reader, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(writer, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(reader, "DELETE", path, source)
	unbound := object.remove(runtime_action_input_at(reader, "GET", path, source), ["action"])
	decision.action_request with input as unbound
	not decision.allow with input as unbound

	every operation in ["advance", "rechecks", "revisions"] {
		mutation := concat("/", [path, operation])
		decision.allow with input as runtime_action_input_at(writer, "POST", mutation, source)
		not decision.allow with input as runtime_action_input_at(reader, "POST", mutation, source)
		not decision.allow with input as runtime_action_input_at(reader, "GET", mutation, source)
		not decision.allow with input as runtime_action_input_at(read_only_writer, "POST", mutation, source)
		not decision.allow with input as runtime_action_input_at(foreign_writer, "POST", mutation, source)
		not decision.allow with input as runtime_action_input_at(other_action, "POST", mutation, source)
	}
	every wrong_path in [prefix, path, concat("/", [path, "stop"]), concat("/", [prefix, "!invalid", "advance"]), "/api/v1/control/runs"] {
		not decision.allow with input as runtime_action_input_at(writer, "POST", wrong_path, source)
	}
	every wrong_path in [prefix, concat("/", [prefix, "!invalid"]), "/api/v1/control/jobs/watch-1"] {
		not decision.allow with input as runtime_action_input_at(reader, "GET", wrong_path, source)
	}
	decision.allow with input as runtime_action_input_at(other_action, "POST", "/api/v1/control/runs", source)
}

test_private_source_discovery_cannot_authorize_materialization if {
	permission := "evidence.discover"
	candidate := runtime_action_input(permission, "runtime.fabric.private_source.discover", "request_bound", "", [permission])
	action_permission.allow with input as runtime_action_input_at(candidate, "POST", "/api/v1/fabric/private-sources/discover", "canonical_role_permissions")
	not action_permission.allow with input as runtime_action_input_at(candidate, "POST", "/api/v1/fabric/private-sources/materialize", "canonical_role_permissions")
}

test_source_claim_reads_require_the_exact_get_and_tenant if {
	permission := "runs.review"
	resource := "runtime.evidence.source_claim.read"
	source := "canonical_role_permissions"
	collection := "/api/v1/evidence/source-claims"
	detail := concat("/", [collection, "local-factual-r1"])
	reader := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", [permission])
	foreign := runtime_action_input(permission, resource, "tenant_collection", "tenant-b", [permission])
	viewer := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", ["runs.view"])
	every path in [detail, collection] {
		unbound := object.remove(runtime_action_input_at(reader, "GET", path, source), ["action"])
		decision.action_request with input as unbound
		not decision.allow with input as unbound
		decision.allow with input as runtime_action_input_at(reader, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(reader, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(foreign, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(viewer, "GET", path, source)
	}
	every path in ["/api/v1/evidence/source-claims-other", concat("/", [collection, ""]), concat("/", [detail, "extra"])] {
		not decision.allow with input as runtime_action_input_at(reader, "GET", path, source)
	}
}

test_holder_comparison_requires_its_exact_bound_use if {
	permission := "evidence.resolve"
	resource := "runtime.fabric.holder_compute.compare_to_target"
	path := "/api/v1/fabric/holder-compute/compare-to-target"
	source := "canonical_role_permissions"
	authorized := runtime_action_input(permission, resource, "request_bound", "", [permission])
	wrong_authority := runtime_action_input(permission, resource, "tenant_collection", "", [permission])
	action_permission.allow with input as runtime_action_input_at(authorized, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(authorized, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(authorized, "POST", "/api/v1/fabric/holder-compute/receive", source)
	not action_permission.allow with input as runtime_action_input_at(wrong_authority, "POST", path, source)
}

test_organization_appointment_preserves_deployment_only_boundary if {
	candidate := runtime_action_input("jobs.cancel", "runtime.control_job.cancel", "ownership_verified", "tenant-a", ["jobs.cancel"])
	path := "/api/v1/control/jobs/job-a/cancel"
	action_permission.allow with input as runtime_action_input_at(candidate, "POST", path, "deployment_service_principal")
	not action_permission.allow with input as runtime_action_input_at(candidate, "POST", path, "organization_appointment")
}

owned_action_contracts := {
{"permission": permission, "resource_class": resource_class} |
	some permission
	some resource_class, authorities in action_permission.action_contracts[permission]
	"ownership_verified" in authorities
}

test_pause_and_resume_follow_the_selected_job_operation if {
	every operation in {"pause", "resume"} {
		kind := sprintf("runtime.control_job.%s", [operation])
		path := protected_owned_action_examples[kind].path
		source := "canonical_role_permissions"
		selected := runtime_action_input("runs.launch", kind, "ownership_verified", "tenant-a", ["runs.launch"])
		action_permission.allow with input as runtime_action_input_at(selected, "POST", path, source)
		not action_permission.allow with input as runtime_action_input_at(selected, "GET", path, source)
		foreign := runtime_action_input("runs.launch", kind, "ownership_verified", "tenant-b", ["runs.launch"])
		not action_permission.allow with input as runtime_action_input_at(foreign, "POST", path, source)
	}
}

wrong_owned_action_contracts := {
{"permission": permission, "resource_class": resource_class, "authority": wrong_authority} |
	some permission
	some resource_class, authorities in action_permission.action_contracts[permission]
	"ownership_verified" in authorities
	some wrong_authority in {"candidate", "tenant_collection"}
	not wrong_authority in authorities
}

protected_owned_action_examples := {
	"runtime.artifact.policy_view": {
		"method": "GET",
		"path": "/api/v1/artifacts/sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/policy-view",
		"source": "canonical_role_permissions",
	},
	"runtime.control_job.cancel": {
		"method": "POST",
		"path": "/api/v1/control/jobs/job-a/cancel",
		"source": "deployment_service_principal",
	},
	"runtime.control_job.pause": {
		"method": "POST",
		"path": "/api/v1/control/jobs/job-a/pause",
		"source": "canonical_role_permissions",
	},
	"runtime.control_job.resume": {
		"method": "POST",
		"path": "/api/v1/control/jobs/job-a/resume",
		"source": "canonical_role_permissions",
	},
	"runtime.control_job.status": {
		"method": "GET",
		"path": "/api/v1/control/jobs/job-a",
		"source": "canonical_role_permissions",
	},
	"runtime.run.human_decision": {
		"method": "POST",
		"path": "/api/v1/runs/run-a/human-decisions",
		"source": "canonical_role_permissions",
	},
	"runtime.run.human_decision_positions": {
		"method": "GET",
		"path": "/api/v1/runs/run-a/human-decision-positions",
		"source": "canonical_role_permissions",
	},
	"runtime.run.human_decision_record": {
		"method": "GET",
		"path": "/api/v1/runs/run-a/human-decisions",
		"source": "canonical_role_permissions",
	},
	"runtime.run.human_decision_recovery": {
		"method": "POST",
		"path": "/api/v1/runs/run-a/human-decisions/recovery",
		"source": "canonical_role_permissions",
	},
	"runtime.run.design_workspace_executor": {
		"method": "GET",
		"path": "/api/v1/runs/run-a/design-workspace-executor",
		"source": "canonical_role_permissions",
	},
	"runtime.run.model_input_use_result": {
		"method": "GET",
		"path": "/api/v1/runs/run-a/model-input-use/job-a/n5-result",
		"source": "canonical_role_permissions",
	},
}

test_policy_revision_branch_requires_exact_route_permission_and_tenant if {
	path := "/api/v1/control/policy-revisions/run-a/branches"
	reader := runtime_action_input("runs.view", "runtime.policy_revision.read", "tenant_collection", "tenant-a", ["runs.view"])
	editor := runtime_action_input("runs.launch", "runtime.policy_revision.edit", "tenant_collection", "tenant-a", ["runs.launch"])
	foreign := runtime_action_input("runs.launch", "runtime.policy_revision.edit", "tenant_collection", "tenant-b", ["runs.launch"])
	source := "canonical_role_permissions"
	action_permission.allow with input as runtime_action_input_at(reader, "GET", path, source)
	action_permission.allow with input as runtime_action_input_at(editor, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(reader, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(editor, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(foreign, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(editor, "POST", sprintf("%s/extra", [path]), source)
}

test_policy_revision_offline_grant_has_only_the_exact_editor_route if {
	path := "/api/v1/control/policy-revisions/run-a/offline-grants"
	reader := runtime_action_input("runs.view", "runtime.policy_revision.read", "tenant_collection", "tenant-a", ["runs.view"])
	editor := runtime_action_input("runs.launch", "runtime.policy_revision.edit", "tenant_collection", "tenant-a", ["runs.launch"])
	foreign := runtime_action_input("runs.launch", "runtime.policy_revision.edit", "tenant_collection", "tenant-b", ["runs.launch"])
	source := "canonical_role_permissions"
	action_permission.allow with input as runtime_action_input_at(editor, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(reader, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(reader, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(foreign, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(editor, "POST", sprintf("%s/extra", [path]), source)
}

test_composer_bootstrap_allows_only_the_two_bound_gets_for_a_launcher if {
	source := "canonical_role_permissions"
	paths := {
		"runtime.control.capabilities": "/api/v1/control/capabilities",
		"runtime.control.llm_profiles": "/api/v1/control/llm/profiles",
	}
	every resource, path in paths {
		launch := runtime_action_input("runs.launch", resource, "tenant_collection", "tenant-a", ["runs.launch"])
		foreign := runtime_action_input("runs.launch", resource, "tenant_collection", "tenant-b", ["runs.launch"])
		viewer := runtime_action_input("runs.launch", resource, "tenant_collection", "tenant-a", ["runs.view"])
		decision.allow with input as runtime_action_input_at(launch, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(foreign, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(viewer, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(launch, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(launch, "GET", concat("/", [path, "extra"]), source)
	}
}

test_problem_framing_keeps_submission_and_exact_read_distinct if {
	source := "canonical_role_permissions"
	submit_path := "/api/v1/control/runs/nl/framing"
	read_path := concat("/", [submit_path, "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
	submit := runtime_action_input("runs.launch", "runtime.run_collection.nl_framing", "tenant_collection", "tenant-a", ["runs.launch"])
	read := runtime_action_input("runs.view", "runtime.run_collection.nl_framing.read", "tenant_collection", "tenant-a", ["runs.view"])
	foreign := runtime_action_input("runs.view", "runtime.run_collection.nl_framing.read", "tenant_collection", "tenant-b", ["runs.view"])
	viewer := runtime_action_input("runs.launch", "runtime.run_collection.nl_framing", "tenant_collection", "tenant-a", ["runs.view"])
	decision.allow with input as runtime_action_input_at(submit, "POST", submit_path, source)
	decision.allow with input as runtime_action_input_at(read, "GET", read_path, source)
	not decision.allow with input as runtime_action_input_at(viewer, "POST", submit_path, source)
	not decision.allow with input as runtime_action_input_at(foreign, "GET", read_path, source)
	not decision.allow with input as runtime_action_input_at(submit, "POST", read_path, source)
	not decision.allow with input as runtime_action_input_at(read, "GET", submit_path, source)
}

test_context_candidate_creation_paths_require_launch_and_exact_binding if {
	permission := "runs.launch"
	resource := "runtime.evidence.context_candidate.create"
	source := "canonical_role_permissions"
	paths := {
		"/api/v1/evidence/context-candidates/case-a",
		"/api/v1/evidence/context-candidates/case-a/proposal",
		"/api/v1/evidence/context-candidates/case-a/cancel",
		"/api/v1/evidence/context-candidates/case-a/confirm",
		"/api/v1/evidence/context-candidates/case-a/source-claim-candidate",
	}
	launcher := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", [permission])
	foreign := runtime_action_input(permission, resource, "tenant_collection", "tenant-b", [permission])
	viewer := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", ["runs.view"])
	wrong_authority := runtime_action_input(permission, resource, "request_bound", "", [permission])
	wrong_resource := runtime_action_input(permission, "runtime.run_collection", "tenant_collection", "tenant-a", [permission])
	every path in paths {
		decision.allow with input as runtime_action_input_at(launcher, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(launcher, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(foreign, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(viewer, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(wrong_authority, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(wrong_resource, "POST", path, source)
	}
	every path in {
		"/api/v1/evidence/context-candidates/case-a/source-claim-candidate/extra",
		"/api/v1/evidence/context-candidates/case-a/source-claim-candidates",
		"/api/v1/evidence/context-candidates/case-a/source-claim-candidate-extra",
	} {
		not decision.allow with input as runtime_action_input_at(launcher, "POST", path, source)
	}
}

test_context_window_read_requires_review_and_exact_read_path if {
	permission := "runs.review"
	resource := "runtime.evidence.context_candidate.read"
	source := "canonical_role_permissions"
	path := "/api/v1/evidence/context-candidates/case-a/windows"
	reader := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", [permission])
	viewer := runtime_action_input("runs.view", resource, "tenant_collection", "tenant-a", ["runs.view"])
	foreign := runtime_action_input(permission, resource, "tenant_collection", "tenant-b", [permission])
	wrong_resource := runtime_action_input(permission, "runtime.case_inspection", "tenant_collection", "tenant-a", [permission])
	decision.allow with input as runtime_action_input_at(reader, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(viewer, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(foreign, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(wrong_resource, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(reader, "POST", path, source)
	not decision.allow with input as runtime_action_input_at(reader, "GET", concat("", [path, "/extra"]), source)
	not decision.allow with input as runtime_action_input_at(reader, "GET", concat("", [path, "-extra"]), source)
}

test_human_decision_reads_and_writes_keep_their_exact_route_and_owned_run if {
	positions := "/api/v1/runs/run-a/human-decision-positions"
	record := "/api/v1/runs/run-a/human-decisions"
	source := "canonical_role_permissions"
	read := "runs.review"
	write := "runs.human_decisions.create"
	reader := runtime_action_input(read, "runtime.run.human_decision_positions", "ownership_verified", "tenant-a", [read])
	record_reader := runtime_action_input(read, "runtime.run.human_decision_record", "ownership_verified", "tenant-a", [read])
	writer := runtime_action_input(write, "runtime.run.human_decision", "ownership_verified", "tenant-a", [write])
	viewer := runtime_action_input(read, "runtime.run.human_decision_positions", "ownership_verified", "tenant-a", ["runs.view"])
	foreign := runtime_action_input(read, "runtime.run.human_decision_positions", "ownership_verified", "tenant-b", [read])
	wrong_resource := runtime_action_input(read, "runtime.run.human_decision_gate", "ownership_verified", "tenant-a", [read])

	decision.allow with input as runtime_action_input_at(reader, "GET", positions, source)
	decision.allow with input as runtime_action_input_at(record_reader, "GET", record, source)
	decision.allow with input as runtime_action_input_at(writer, "POST", positions, source)
	decision.allow with input as runtime_action_input_at(writer, "POST", record, source)
	not decision.allow with input as runtime_action_input_at(reader, "GET", record, source)
	not decision.allow with input as runtime_action_input_at(record_reader, "GET", positions, source)
	not decision.allow with input as runtime_action_input_at(writer, "GET", positions, source)
	not decision.allow with input as runtime_action_input_at(reader, "POST", positions, source)
	not decision.allow with input as runtime_action_input_at(viewer, "GET", positions, source)
	not decision.allow with input as runtime_action_input_at(foreign, "GET", positions, source)
	not decision.allow with input as runtime_action_input_at(wrong_resource, "GET", positions, source)
	not decision.allow with input as runtime_action_input_at(reader, "GET", concat("/", [positions, "extra"]), source)

	unbound := object.remove(runtime_action_input_at(reader, "GET", positions, source), ["action"])
	decision.action_request with input as unbound
	not decision.allow with input as unbound
}

test_local_policy_target_read_requires_review_and_exact_read_path if {
	permission := "runs.review"
	resource := "runtime.evidence.policy_target.local_read"
	source := "canonical_role_permissions"
	path := "/api/v1/evidence/context-candidates/case-a/policy-target"
	reader := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", [permission])
	viewer := runtime_action_input("runs.view", resource, "tenant_collection", "tenant-a", ["runs.view"])
	foreign := runtime_action_input(permission, resource, "tenant_collection", "tenant-b", [permission])
	action_permission.allow with input as runtime_action_input_at(reader, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(viewer, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(foreign, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(reader, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(
		reader,
		"GET",
		"/api/v1/evidence/context-candidates/case-a/policy-target/extra",
		source,
	)
}

test_design_workspace_executor_does_not_admit_review if {
	path := "/api/v1/runs/run-a/design-workspace-executor"
	reader := runtime_action_input("runs.view", "runtime.run.design_workspace_executor", "ownership_verified", "tenant-a", ["runs.view"])
	source := "canonical_role_permissions"
	action_permission.allow with input as runtime_action_input_at(reader, "GET", path, source)
	not action_permission.allow with input as runtime_action_input_at(reader, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(reader, "GET", "/api/v1/runs/run-a/case-inspection", source)
	not action_permission.allow with input as runtime_action_input_at(reader, "GET", "/api/v1/runs/run-a/design-workspace", source)
}

owned_action_input(contract, authority, tenant, grants) := runtime_action_input_at(
	runtime_action_input(contract.permission, contract.resource_class, authority, tenant, grants),
	example.method,
	example.path,
	example.source,
) if {
	example := object.get(protected_owned_action_examples, contract.resource_class, {
		"method": "POST",
		"path": "/api/v1/runtime-mutation",
		"source": "canonical_role_permissions",
	})
}

runtime_service_read_input(path, resource_tenant, grants, source) := {
	"request": {
		"method": "GET",
		"path": path,
	},
	"identity": {
		"tenant_id": "tenant-a",
		"roles": ["admin"],
		"permissions": grants,
		"authorization_source": source,
	},
	"resource": {
		"tenant_id": resource_tenant,
		"kind": "http_resource",
	},
}

test_allows_exact_permission_resource_authority_contract if {
	action_permission.allow with input as runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["runs.launch"],
	)
}

candidate_terminal_custody_path := "/api/v1/runs/run-c/candidate-acquisition-experiment/route-c/terminal-custody"

candidate_terminal_custody_input(path, resource_class, method) := object.union(
	runtime_action_input_with_method(
		"evidence.acquire",
		resource_class,
		"request_bound",
		"",
		["evidence.acquire"],
		method,
	),
	{
		"peer": {"spiffe_id": ""},
		"request": {"method": method, "path": path},
	},
)

test_allows_exact_candidate_terminal_custody_contract if {
	decision.allow with input as candidate_terminal_custody_input(
		candidate_terminal_custody_path,
		"runtime.evidence.acquisition.candidate_experiment.terminal_custody",
		"POST",
	)
}

test_candidate_terminal_custody_path_rejects_ordinary_acquisition_resource if {
	not action_permission.allow with input as candidate_terminal_custody_input(
		candidate_terminal_custody_path,
		"runtime.evidence.acquisition",
		"POST",
	)
}

test_candidate_terminal_custody_resource_rejects_other_paths_and_methods if {
	custody_class := "runtime.evidence.acquisition.candidate_experiment.terminal_custody"
	every path in [
		"/api/v1/runs/run-c/fake-relay",
		sprintf("%s/extra", [candidate_terminal_custody_path]),
		sprintf("/prefix%s", [candidate_terminal_custody_path]),
	] {
		not action_permission.allow with input as candidate_terminal_custody_input(
			path,
			custody_class,
			"POST",
		)
	}
	not action_permission.allow with input as candidate_terminal_custody_input(
		candidate_terminal_custody_path,
		custody_class,
		"GET",
	)
}

model_revision_terminal_custody_path := "/api/v1/runs/run-c/acquisition-routes/route-c/terminal-custody"

model_revision_terminal_custody_input(path, resource_class, method) := object.union(
	runtime_action_input_with_method(
		"evidence.acquire",
		resource_class,
		"request_bound",
		"",
		["evidence.acquire"],
		method,
	),
	{
		"peer": {"spiffe_id": ""},
		"request": {"method": method, "path": path},
	},
)

test_allows_exact_model_revision_terminal_custody_contract if {
	decision.allow with input as model_revision_terminal_custody_input(
		model_revision_terminal_custody_path,
		"runtime.evidence.acquisition.model_revision_terminal_custody",
		"POST",
	)
}

test_model_revision_terminal_custody_rejects_ordinary_acquisition_resource if {
	not action_permission.allow with input as model_revision_terminal_custody_input(
		model_revision_terminal_custody_path,
		"runtime.evidence.acquisition",
		"POST",
	)
}

test_model_revision_terminal_custody_rejects_other_paths_methods_and_resources if {
	custody_class := "runtime.evidence.acquisition.model_revision_terminal_custody"
	every path in [
		"/api/v1/runs/run-c/acquisition-routes/route-c/decision-request",
		sprintf("%s/extra", [model_revision_terminal_custody_path]),
		sprintf("/prefix%s", [model_revision_terminal_custody_path]),
	] {
		not action_permission.allow with input as model_revision_terminal_custody_input(
			path,
			custody_class,
			"POST",
		)
	}
	every method in {"GET", "PUT", "PATCH", "DELETE"} {
		not action_permission.allow with input as model_revision_terminal_custody_input(
			model_revision_terminal_custody_path,
			custody_class,
			method,
		)
	}
	not action_permission.allow with input as model_revision_terminal_custody_input(
		model_revision_terminal_custody_path,
		"runtime.evidence.acquisition.candidate_experiment.terminal_custody",
		"POST",
	)
}

test_model_revision_terminal_custody_keeps_existing_evidence_acquire_route if {
	action_permission.allow with input as model_revision_terminal_custody_input(
		"/api/v1/runs/run-c/acquisition-routes/route-c/decision-request",
		"runtime.evidence.acquisition",
		"POST",
	)
}

test_every_ownership_verified_contract_requires_exact_grant_and_tenant if {
	count(owned_action_contracts) > 0
	every contract in owned_action_contracts {
		action_permission.allow with input as owned_action_input(
			contract,
			"ownership_verified",
			"tenant-a",
			[contract.permission],
		)
		not action_permission.allow with input as owned_action_input(
			contract,
			"ownership_verified",
			"tenant-a",
			[],
		)
		not action_permission.allow with input as owned_action_input(
			contract,
			"ownership_verified",
			"tenant-b",
			[contract.permission],
		)
	}
}

test_saved_draft_render_requires_exact_permission_owner_and_tenant if {
	permission := "artifacts.render"
	resource_class := "runtime.artifact_bureaucratic_draft"
	path := "/api/v1/artifacts/sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/drafts"
	source := "organization_appointment"
	allowed := runtime_action_input(permission, resource_class, "ownership_verified", "tenant-a", [permission])
	no_permission := runtime_action_input(permission, resource_class, "ownership_verified", "tenant-a", ["runs.view"])
	foreign := runtime_action_input(permission, resource_class, "ownership_verified", "tenant-b", [permission])
	wrong_authority := runtime_action_input(permission, resource_class, "candidate", "tenant-a", [permission])
	wrong_resource := runtime_action_input(permission, "runtime.artifact_bureaucratic_draft.unrecognized", "ownership_verified", "tenant-a", [permission])
	action_permission.allow with input as runtime_action_input_at(allowed, "POST", path, source)
	action_permission.allow with input as runtime_action_input_at(allowed, "GET", concat("/", [path, "/sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/export"]), source)
	not action_permission.allow with input as runtime_action_input_at(no_permission, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(foreign, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(wrong_authority, "POST", path, source)
	not action_permission.allow with input as runtime_action_input_at(wrong_resource, "POST", path, source)
}

test_every_ownership_verified_contract_rejects_tenant_compatible_wrong_authority if {
	count(owned_action_contracts) > 0
	count(wrong_owned_action_contracts) > 0
	every contract in wrong_owned_action_contracts {
		not action_permission.allow with input as owned_action_input(
			contract,
			contract.authority,
			"tenant-a",
			[contract.permission],
		)
	}
}

test_mixed_deployment_grants_keep_launch_read_and_cancel_distinct if {
	grants := ["jobs.cancel", "runs.launch", "runs.view", "sources.registered_sql.admit"]
	path := "/api/v1/control/jobs/job-a/cancel"
	source := "deployment_service_principal"
	launch := runtime_action_input("runs.launch", "runtime.run_collection", "tenant_collection", "tenant-a", grants)
	cancel := runtime_action_input("jobs.cancel", "runtime.control_job.cancel", "ownership_verified", "tenant-a", grants)
	read := runtime_action_input("runs.view", "runtime.control_job.status", "ownership_verified", "tenant-a", grants)
	decision.allow with input as runtime_action_input_at(launch, "POST", "/api/v1/control/runs", source)
	decision.allow with input as runtime_action_input_at(read, "GET", "/api/v1/control/jobs/job-a", source)
	decision.allow with input as runtime_action_input_at(cancel, "POST", path, source)
	not decision.allow with input as runtime_action_input_at(cancel, "POST", path, "canonical_role_permissions")
	not decision.allow with input as runtime_action_input_at(launch, "POST", path, source)
	not decision.allow with input as runtime_action_input_at(cancel, "POST", "/api/v1/control/runs", source)
	not decision.allow with input as runtime_action_input_at(cancel, "GET", path, source)
}

test_registered_sql_requires_the_exact_deployment_grant_operation_and_path if {
	base_path := "/api/v1/control/registered-sql"
	source := "deployment_service_principal"
	operations := {
		"admit": {"resource": "materialization", "path": "materializations"},
		"register": {"resource": "registration", "path": "registrations"},
		"withdraw": {"resource": "withdrawal", "path": "withdrawals"},
	}
	every operation, contract in operations {
		permission := sprintf("sources.registered_sql.%s", [operation])
		resource := sprintf("runtime.registered_sql.%s", [contract.resource])
		path := sprintf("%s/%s", [base_path, contract.path])
		exact := runtime_action_input(permission, resource, "request_bound", "", [permission])
		ordinary_grant := runtime_action_input(permission, resource, "request_bound", "", ["evidence.acquire"])
		decision.allow with input as runtime_action_input_at(exact, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(exact, "POST", path, "canonical_role_permissions")
		not decision.allow with input as runtime_action_input_at(ordinary_grant, "POST", path, source)
		sibling_paths := {other.path | some sibling, other in operations; sibling != operation}
		every sibling in sibling_paths {
			sibling_path := sprintf("%s/%s", [base_path, sibling])
			not decision.allow with input as runtime_action_input_at(exact, "POST", sibling_path, source)
		}
	}
}

test_native_terminal_custody_is_distinct_from_ordinary_use if {
	path := "/api/v1/runs/run-a/model-input-use/job-a/terminal-custody"
	source := "canonical_role_permissions"
	ordinary := runtime_action_input("runs.launch", "runtime.evidence.model_input.use", "request_bound", "", ["runs.launch"])
	custody := runtime_action_input("runs.launch", "runtime.evidence.model_input.use.terminal_custody", "request_bound", "", ["runs.launch"])
	decision.allow with input as runtime_action_input_at(custody, "POST", path, source)
	not decision.allow with input as runtime_action_input_at(ordinary, "POST", path, source)
	not decision.allow with input as runtime_action_input_at(custody, "GET", path, source)
}

test_protected_result_get_requires_its_bound_action if {
	path := "/api/v1/runs/run-a/model-input-use/job-a/n5-result"
	resource := "runtime.run.model_input_use_result"
	scoped := runtime_action_input("runs.review", resource, "ownership_verified", "tenant-a", ["runs.review"])
	selected := runtime_action_input_at(scoped, "GET", path, "canonical_role_permissions")
	decision.allow with input as selected

	legacy_identity := object.remove(selected.identity, {"authorization_source", "permissions"})
	unbound := object.remove(selected, {"action", "identity"})
	legacy := object.union(unbound, {"identity": legacy_identity})
	not decision.allow with input as legacy
	ordinary_read := object.union(legacy, {"request": {"method": "GET", "path": "/api/v1/runs/run-a"}})
	decision.allow with input as ordinary_read
}

test_allows_candidate_predictive_calibration_write_for_run_owner if {
	action_permission.allow with input as runtime_action_input(
		"runs.feedback.evaluate",
		"runtime.run.predictive_calibration",
		"ownership_verified",
		"tenant-a",
		["runs.feedback.evaluate"],
	)
}

test_allows_candidate_predictive_calibration_read_for_run_owner if {
	action_permission.allow with input as runtime_action_input_with_method(
		"runs.review",
		"runtime.run.predictive_calibration",
		"ownership_verified",
		"tenant-a",
		["runs.review"],
		"GET",
	)
}

test_denies_candidate_predictive_calibration_write_for_another_tenant if {
	not action_permission.allow with input as runtime_action_input(
		"runs.feedback.evaluate",
		"runtime.run.predictive_calibration",
		"ownership_verified",
		"tenant-b",
		["runs.feedback.evaluate"],
	)
}

test_denies_candidate_predictive_calibration_read_for_another_tenant if {
	not action_permission.allow with input as runtime_action_input_with_method(
		"runs.review",
		"runtime.run.predictive_calibration",
		"ownership_verified",
		"tenant-b",
		["runs.review"],
		"GET",
	)
}

test_denies_candidate_predictive_calibration_write_without_run_ownership if {
	not action_permission.allow with input as runtime_action_input(
		"runs.feedback.evaluate",
		"runtime.run.predictive_calibration",
		"tenant_collection",
		"tenant-a",
		["runs.feedback.evaluate"],
	)
}

test_denies_candidate_predictive_calibration_read_without_run_ownership if {
	not action_permission.allow with input as runtime_action_input_with_method(
		"runs.review",
		"runtime.run.predictive_calibration",
		"tenant_collection",
		"tenant-a",
		["runs.review"],
		"GET",
	)
}

test_denies_candidate_predictive_calibration_write_without_permission if {
	not action_permission.allow with input as runtime_action_input(
		"runs.feedback.evaluate",
		"runtime.run.predictive_calibration",
		"ownership_verified",
		"tenant-a",
		["runs.review"],
	)
}

test_denies_permission_absent_from_principal_grants if {
	not action_permission.allow with input as runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["runs.view"],
	)
}

test_denies_unknown_action_permission if {
	not action_permission.allow with input as runtime_action_input(
		"runs.launch.synonym",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["runs.launch.synonym"],
	)
}

test_denies_unknown_resource_class if {
	not action_permission.allow with input as runtime_action_input(
		"runs.launch",
		"runtime.run_collection.synonym",
		"tenant_collection",
		"tenant-a",
		["runs.launch"],
	)
}

test_denies_unknown_binding_authority if {
	not action_permission.allow with input as runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"self_asserted",
		"tenant-a",
		["runs.launch"],
	)
}

test_denies_known_values_in_wrong_contract if {
	not action_permission.allow with input as runtime_action_input(
		"evidence.acquire",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["evidence.acquire"],
	)
}

test_denies_unknown_authorization_source if {
	candidate := runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["runs.launch"],
	)
	malformed := object.union(candidate, {"identity": object.union(candidate.identity, {"authorization_source": "client_self_assertion"})})
	not action_permission.allow with input as malformed
}

test_denies_unknown_extra_principal_grant if {
	not action_permission.allow with input as runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["runs.launch", "runs.launch.synonym"],
	)
}

test_denies_resource_kind_that_discards_binding_authority if {
	candidate := runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-a",
		["runs.launch"],
	)
	malformed := object.union(candidate, {"resource": object.union(candidate.resource, {"kind": "runtime.run_collection"})})
	not action_permission.allow with input as malformed
}

test_denies_cross_tenant_owned_resource if {
	not action_permission.allow with input as runtime_action_input(
		"runs.launch",
		"runtime.run_collection",
		"tenant_collection",
		"tenant-b",
		["runs.launch"],
	)
}

test_denies_fabricated_tenant_on_unscoped_resource if {
	not action_permission.allow with input as runtime_action_input(
		"evidence.acquire",
		"runtime.evidence.acquisition",
		"request_bound",
		"tenant-a",
		["evidence.acquire"],
	)
}

test_denies_unsafe_request_without_action_contract if {
	not action_permission.allow with input as {
		"request": {"method": "DELETE", "path": "/api/v1/runtime-mutation"},
		"identity": {"tenant_id": "tenant-a"},
		"resource": {},
	}
}

test_denies_malformed_action_without_evaluation_error if {
	not action_permission.allow with input as {
		"request": {"method": "DELETE", "path": "/api/v1/runtime-mutation"},
		"identity": {
			"tenant_id": "tenant-a",
			"permissions": ["runs.launch"],
			"authorization_source": "canonical_role_permissions",
		},
		"action": "runs.launch",
		"resource": {
			"tenant_id": "tenant-a",
			"class": "runtime.run_collection",
			"binding_authority": "tenant_collection",
			"kind": "runtime.run_collection.tenant_collection",
		},
	}
}

test_service_job_read_requires_exact_owned_action if {
	source := "deployment_service_principal"
	path := "/api/v1/control/jobs/job-1"
	grants := ["runs.launch", "runs.view"]
	not decision.allow with input as runtime_service_read_input(
		path,
		"tenant-a",
		grants,
		source,
	)
	authorized := runtime_action_input("runs.view", "runtime.control_job.status", "ownership_verified", "tenant-a", grants)
	unscoped := runtime_action_input("runs.view", "runtime.control_job.status", "content_resolved_unscoped", "", grants)
	decision.allow with input as runtime_action_input_at(authorized, "GET", path, source)
	not decision.allow with input as runtime_action_input_at(authorized, "GET", concat("", [path, "/support-status"]), source)
	not decision.allow with input as runtime_action_input_at(authorized, "POST", path, source)
	not decision.allow with input as runtime_action_input_at(unscoped, "GET", path, source)
}

test_service_read_preserves_exact_canary_run_grant if {
	action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/runs/run-1",
		"tenant-a",
		["runs.launch", "runs.view"],
		"deployment_service_principal",
	)
}

test_service_read_denies_overbroad_role_without_exact_grant if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/runs/run-1",
		"tenant-a",
		["runs.launch"],
		"deployment_service_principal",
	)
}

test_service_read_denies_unknown_path if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/control/data/secret",
		"tenant-a",
		["runs.view"],
		"deployment_service_principal",
	)
}

test_service_read_denies_cross_tenant_resource if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/runs/run-1",
		"tenant-b",
		["runs.view"],
		"deployment_service_principal",
	)
}

test_service_read_denies_unknown_authorization_source if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/runs/run-1",
		"tenant-a",
		["runs.view"],
		"client_self_assertion",
	)
}

test_support_status_read_requires_typed_action_guard if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/control/jobs/job-1/support-status",
		"tenant-a",
		["control.support_status.view"],
		"deployment_service_principal",
	)
}

test_support_status_read_denies_full_job_status if {
	candidate := runtime_action_input(
		"runs.view",
		"runtime.control_job.status",
		"ownership_verified",
		"tenant-a",
		["control.support_status.view"],
	)
	not decision.allow with input as runtime_action_input_at(
		candidate,
		"GET",
		"/api/v1/control/jobs/job-1",
		"deployment_service_principal",
	)
}

test_support_status_read_denies_run_and_artifact_reads if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/runs/run-1",
		"tenant-a",
		["control.support_status.view"],
		"deployment_service_principal",
	)
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/artifacts/sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content",
		"tenant-a",
		["control.support_status.view"],
		"deployment_service_principal",
	)
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/artifacts/sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/download",
		"tenant-a",
		["control.support_status.view"],
		"deployment_service_principal",
	)
}

test_support_status_read_denies_existing_broad_permission if {
	not action_permission.service_read_allow with input as runtime_service_read_input(
		"/api/v1/control/jobs/job-1/support-status",
		"tenant-a",
		["runs.view"],
		"deployment_service_principal",
	)
}

test_support_status_action_allows_exact_deployment_get if {
	candidate := runtime_action_input(
		"control.support_status.view",
		"runtime.control_job.support_status",
		"tenant_collection",
		"tenant-a",
		["control.support_status.view"],
	)
	action_permission.allow with input as runtime_action_input_at(
		candidate,
		"GET",
		"/api/v1/control/jobs/job-1/support-status",
		"deployment_service_principal",
	)
}

test_support_status_action_denies_canonical_role_and_wrong_path if {
	candidate := runtime_action_input(
		"control.support_status.view",
		"runtime.control_job.support_status",
		"tenant_collection",
		"tenant-a",
		["control.support_status.view"],
	)
	not action_permission.allow with input as runtime_action_input_at(
		candidate,
		"GET",
		"/api/v1/control/jobs/job-1/support-status",
		"canonical_role_permissions",
	)
	not action_permission.allow with input as runtime_action_input_at(
		candidate,
		"GET",
		"/api/v1/control/jobs/job-1",
		"deployment_service_principal",
	)
}

test_support_status_action_denies_foreign_tenant_and_wrong_method if {
	foreign := runtime_action_input(
		"control.support_status.view",
		"runtime.control_job.support_status",
		"tenant_collection",
		"tenant-b",
		["control.support_status.view"],
	)
	not action_permission.allow with input as runtime_action_input_at(
		foreign,
		"GET",
		"/api/v1/control/jobs/job-1/support-status",
		"deployment_service_principal",
	)
	candidate := runtime_action_input(
		"control.support_status.view",
		"runtime.control_job.support_status",
		"tenant_collection",
		"tenant-a",
		["control.support_status.view"],
	)
	not action_permission.allow with input as runtime_action_input_at(
		candidate,
		"POST",
		"/api/v1/control/jobs/job-1/support-status",
		"deployment_service_principal",
	)
}

test_pre_admission_recovery_requires_its_exact_human_launch_grant if {
	permission := "runs.launch"
	resource := "runtime.control_pre_admission_attempt.recovery"
	source := "canonical_role_permissions"
	provisional := runtime_action_input(permission, resource, "tenant_collection", "tenant-a", [permission])
	human := object.union(provisional, {"identity": object.union(provisional.identity, {"principal_type": "user"})})
	service := object.union(human, {"identity": object.union(human.identity, {"principal_type": "service"})})
	paths := {
		"/api/v1/control/admission-attempts/by-idempotency-key",
		"/api/v1/control/admission-attempts/0123456789abcdef0123456789abcdef",
	}
	every path in paths {
		decision.allow with input as runtime_action_input_at(human, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(service, "GET", path, source)
		not decision.allow with input as runtime_action_input_at(human, "GET", path, "deployment_service_principal")
		not decision.allow with input as runtime_action_input_at(human, "POST", path, source)
		not decision.allow with input as runtime_action_input_at(human, "GET", sprintf("%s/other", [path]), source)
	}
}
