// GENERATED FILE. DO NOT EDIT.
// Source: schemas/runtime_api_v1.openapi.json

export class RuntimeApiClient {
  constructor(options) {
    this.baseUrl = String(options.baseUrl || "").replace(/\/$/, "");
    this.headers = options.headers || {};
    this.fetchImpl = options.fetchImpl || fetch;
  }

  async request(
    method,
    path,
    query,
    body,
    requestHeaders,
    responseMode = "json",
  ) {
    const suffix = query && query.toString() ? `?${query.toString()}` : "";
    const url = `${this.baseUrl}${path}${suffix}`;
    const headers = new Headers(this.headers);
    if (body !== undefined && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    if (requestHeaders !== undefined) {
      new Headers(requestHeaders).forEach((value, key) => {
        headers.set(key, value);
      });
    }
    const response = await this.fetchImpl(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) {
      const body = await response.text();
      throw new Error(
        `Runtime API request failed: ${response.status} ${response.statusText} ${body}`,
      );
    }
    if (responseMode === "arrayBuffer") {
      return await response.arrayBuffer();
    }
    return await response.json();
  }

  buildQuery(params) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params || {})) {
      if (value === undefined || value === null) {
        continue;
      }
      if (Array.isArray(value)) {
        for (const item of value) {
          query.append(key, String(item));
        }
        continue;
      }
      if (value instanceof Date) {
        query.append(key, value.toISOString());
        continue;
      }
      query.append(key, String(value));
    }
    return query;
  }

  readWireParam(params, name, required = false) {
    const value =
      params != null && Object.hasOwn(params, name) ? params[name] : undefined;
    if (required && value === undefined) {
      throw new TypeError(`Missing required Runtime API parameter: ${name}`);
    }
    return value;
  }

  async getAttractorAnalysis(params) {
    const path = `/api/v1/analysis/${encodeURIComponent(String(this.readWireParam(params, "analysis_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getAnalysisBasinMap(params) {
    const path = `/api/v1/analysis/${encodeURIComponent(String(this.readWireParam(params, "analysis_id", true)))}/basin/${encodeURIComponent(String(this.readWireParam(params, "basin_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getAnalysisContinuationBranch(params) {
    const path = `/api/v1/analysis/${encodeURIComponent(String(this.readWireParam(params, "analysis_id", true)))}/branch/${encodeURIComponent(String(this.readWireParam(params, "branch_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getArtifactBatch(params) {
    const path = `/api/v1/artifacts/batch`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getArtifactManifest(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getArtifactContent(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/content`;
    const query = this.buildQuery({
      ["max_bytes"]: this.readWireParam(params, "max_bytes"),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
      ["technical_inspection_evidence_id"]: this.readWireParam(
        params,
        "technical_inspection_evidence_id",
      ),
      ["technical_inspection_evidence_profile_sha256"]: this.readWireParam(
        params,
        "technical_inspection_evidence_profile_sha256",
      ),
      ["candidate_causal_preview"]: this.readWireParam(
        params,
        "candidate_causal_preview",
      ),
    });
    const requestHeaders = new Headers();
    if (
      params["X-PolicyOS-Artifact-Grant"] !== undefined &&
      params["X-PolicyOS-Artifact-Grant"] !== null
    ) {
      requestHeaders.set(
        "X-PolicyOS-Artifact-Grant",
        String(params["X-PolicyOS-Artifact-Grant"]),
      );
    }
    if (
      params["X-PolicyOS-Artifact-Purpose"] !== undefined &&
      params["X-PolicyOS-Artifact-Purpose"] !== null
    ) {
      requestHeaders.set(
        "X-PolicyOS-Artifact-Purpose",
        String(params["X-PolicyOS-Artifact-Purpose"]),
      );
    }
    return this.request("GET", path, query, undefined, requestHeaders);
  }

  async downloadArtifactContent(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/download`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
    });
    const requestHeaders = new Headers();
    if (
      params["X-PolicyOS-Artifact-Grant"] !== undefined &&
      params["X-PolicyOS-Artifact-Grant"] !== null
    ) {
      requestHeaders.set(
        "X-PolicyOS-Artifact-Grant",
        String(params["X-PolicyOS-Artifact-Grant"]),
      );
    }
    if (
      params["X-PolicyOS-Artifact-Purpose"] !== undefined &&
      params["X-PolicyOS-Artifact-Purpose"] !== null
    ) {
      requestHeaders.set(
        "X-PolicyOS-Artifact-Purpose",
        String(params["X-PolicyOS-Artifact-Purpose"]),
      );
    }
    return this.request(
      "GET",
      path,
      query,
      undefined,
      requestHeaders,
      "arrayBuffer",
    );
  }

  async getArtifactLineage(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/lineage`;
    const query = this.buildQuery({
      ["max_depth"]: this.readWireParam(params, "max_depth"),
      ["max_nodes"]: this.readWireParam(params, "max_nodes"),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getPolicyBundleView(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/policy-view`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getPredictiveCoverageDiagnostic(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/predictive-coverage-diagnostic`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getArtifactSchema(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/schema`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
      ["technical_inspection_evidence_id"]: this.readWireParam(
        params,
        "technical_inspection_evidence_id",
      ),
      ["technical_inspection_evidence_profile_sha256"]: this.readWireParam(
        params,
        "technical_inspection_evidence_profile_sha256",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async readBureaucraticDraftVersion(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "packet_id", true)))}/drafts/${encodeURIComponent(String(this.readWireParam(params, "draft_id", true)))}`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async exportBureaucraticDraftVersion(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "packet_id", true)))}/drafts/${encodeURIComponent(String(this.readWireParam(params, "draft_id", true)))}/export`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
      ["format"]: this.readWireParam(params, "format"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async exportBureaucraticArtifact(params) {
    const path = `/api/v1/artifacts/${encodeURIComponent(String(this.readWireParam(params, "packet_id", true)))}/export`;
    const query = this.buildQuery({
      ["format"]: this.readWireParam(params, "format"),
      ["genre"]: this.readWireParam(params, "genre"),
      ["jurisdiction"]: this.readWireParam(params, "jurisdiction"),
      ["template_version"]: this.readWireParam(params, "template_version"),
      ["language"]: this.readWireParam(params, "language"),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
      ["trust_view"]: this.readWireParam(params, "trust_view"),
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getAuthMe(params) {
    const path = `/api/v1/auth/me`;
    const query = this.buildQuery({
      ["include_appointment_fragments"]: this.readWireParam(
        params,
        "include_appointment_fragments",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getControlPreAdmissionAttemptByIdempotencyKey(params) {
    const path = `/api/v1/control/admission-attempts/by-idempotency-key`;
    const query = undefined;
    const requestHeaders = new Headers();
    requestHeaders.set("Idempotency-Key", String(params["Idempotency-Key"]));
    return this.request("GET", path, query, undefined, requestHeaders);
  }

  async getControlPreAdmissionAttemptStatus(params) {
    const path = `/api/v1/control/admission-attempts/${encodeURIComponent(String(this.readWireParam(params, "attempt_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getControlCapabilities() {
    const path = `/api/v1/control/capabilities`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async searchCapabilities(params) {
    const path = `/api/v1/control/capabilities/search`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async listBindingProfiles() {
    const path = `/api/v1/control/data/binding-profiles`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getCacheStatus() {
    const path = `/api/v1/control/data/cache`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async searchDataCatalog(params) {
    const path = `/api/v1/control/data/catalog/search`;
    const query = this.buildQuery({
      ["metric"]: this.readWireParam(params, "metric", true),
      ["geo"]: this.readWireParam(params, "geo"),
      ["limit"]: this.readWireParam(params, "limit"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async listConnectors() {
    const path = `/api/v1/control/data/connectors`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getDataIndexStats() {
    const path = `/api/v1/control/data/index/stats`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async listSourceProfiles() {
    const path = `/api/v1/control/data/profiles`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async listDataPromotionCandidates() {
    const path = `/api/v1/control/data/promotion/candidates`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getPacketDecisionValidity(params) {
    const path = `/api/v1/control/decision-packets/${encodeURIComponent(String(this.readWireParam(params, "decision_packet_ref", true)))}/decision-validity`;
    const query = this.buildQuery({
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async admitEpochValidityBatch(params) {
    const path = `/api/v1/control/decision-validity/epoch-batches`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getControlJobStatus(params) {
    const path = `/api/v1/control/jobs/${encodeURIComponent(String(this.readWireParam(params, "job_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async cancelControlJob(params) {
    const path = `/api/v1/control/jobs/${encodeURIComponent(String(this.readWireParam(params, "job_id", true)))}/cancel`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getControlJobSupportStatus(params) {
    const path = `/api/v1/control/jobs/${encodeURIComponent(String(this.readWireParam(params, "job_id", true)))}/support-status`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getLexGraphStats(params) {
    const path = `/api/v1/control/lex/graph/stats`;
    const query = this.buildQuery({
      ["output_dir"]: this.readWireParam(params, "output_dir", true),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getLexSearchProfile(params) {
    const path = `/api/v1/control/lex/search-profile`;
    const query = this.buildQuery({
      ["output_dir"]: this.readWireParam(params, "output_dir", true),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getLexPipelineStatus(params) {
    const path = `/api/v1/control/lex/status/${encodeURIComponent(String(this.readWireParam(params, "pipeline_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async listLlmProfiles() {
    const path = `/api/v1/control/llm/profiles`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async readObservationLifecycle(params) {
    const path = `/api/v1/control/observation-lifecycle/${encodeURIComponent(String(this.readWireParam(params, "plan_id", true)))}`;
    const query = this.buildQuery({
      ["revision"]: this.readWireParam(params, "revision"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async advanceObservationLifecycle(params) {
    const path = `/api/v1/control/observation-lifecycle/${encodeURIComponent(String(this.readWireParam(params, "plan_id", true)))}/advance`;
    const query = undefined;
    return this.request("POST", path, query, undefined, undefined);
  }

  async recheckObservationLifecycle(params) {
    const path = `/api/v1/control/observation-lifecycle/${encodeURIComponent(String(this.readWireParam(params, "plan_id", true)))}/rechecks`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async reviseObservationLifecycle(params) {
    const path = `/api/v1/control/observation-lifecycle/${encodeURIComponent(String(this.readWireParam(params, "plan_id", true)))}/revisions`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async listControlOutbox(params) {
    const path = `/api/v1/control/outbox`;
    const query = this.buildQuery({
      ["state"]: this.readWireParam(params, "state"),
      ["limit"]: this.readWireParam(params, "limit"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async readPolicyRevision(params) {
    const path = `/api/v1/control/policy-revisions/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}`;
    const query = this.buildQuery({
      ["revision"]: this.readWireParam(params, "revision"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async readPolicyRevisionBranch(params) {
    const path = `/api/v1/control/policy-revisions/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/branches`;
    const query = this.buildQuery({
      ["artifact_id"]: this.readWireParam(params, "artifact_id", true),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async confirmPolicyRevision(params) {
    const path = `/api/v1/control/policy-revisions/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/confirm`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async previewPolicyRevision(params) {
    const path = `/api/v1/control/policy-revisions/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/preview`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async admitRegisteredSqlMaterialization(params) {
    const path = `/api/v1/control/registered-sql/materializations`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async registerSqlSource(params) {
    const path = `/api/v1/control/registered-sql/registrations`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async withdrawRegisteredSqlMaterialization(params) {
    const path = `/api/v1/control/registered-sql/withdrawals`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getNlProblemFraming(params) {
    const path = `/api/v1/control/runs/nl/framing/${encodeURIComponent(String(this.readWireParam(params, "revision_id", true)))}`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunDecisionValidity(params) {
    const path = `/api/v1/control/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/decision-validity`;
    const query = this.buildQuery({
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async submitRunNormativeEvidence(params) {
    const path = `/api/v1/control/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/normative-evidence`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async listControlWorkers(params) {
    const path = `/api/v1/control/workers`;
    const query = this.buildQuery({
      ["active_only"]: this.readWireParam(params, "active_only"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunCompare(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "left_run_id", true)))}/compare/${encodeURIComponent(String(this.readWireParam(params, "right_run_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunEquilibria(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/equilibria`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunErrors(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/errors`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunFeedback(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/feedback`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getGovernanceDebug(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/governance`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getNodeDebug(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/nodes/${encodeURIComponent(String(this.readWireParam(params, "alias", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getNodeSimulationResultCandidate(params) {
    const path = `/api/v1/debug/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/nodes/${encodeURIComponent(String(this.readWireParam(params, "alias", true)))}/simulation-result`;
    const query = this.buildQuery({
      ["artifact_id"]: this.readWireParam(params, "artifact_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async readEvidenceContextCandidate(params) {
    const path = `/api/v1/evidence/context-candidates/${encodeURIComponent(String(this.readWireParam(params, "case_id", true)))}`;
    const query = this.buildQuery({
      ["artifact_id"]: this.readWireParam(params, "artifact_id", true),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async readLocalPolicyTargetContext(params) {
    const path = `/api/v1/evidence/context-candidates/${encodeURIComponent(String(this.readWireParam(params, "case_id", true)))}/policy-target`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async readEvidenceContextWindows(params) {
    const path = `/api/v1/evidence/context-candidates/${encodeURIComponent(String(this.readWireParam(params, "case_id", true)))}/windows`;
    const query = this.buildQuery({
      ["cursor"]: this.readWireParam(params, "cursor"),
      ["limit"]: this.readWireParam(params, "limit"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async listSelectedSourceClaims() {
    const path = `/api/v1/evidence/source-claims`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getCurrentSourceClaim(params) {
    const path = `/api/v1/evidence/source-claims/${encodeURIComponent(String(this.readWireParam(params, "claim_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRuntimeChannelRegistry() {
    const path = `/api/v1/exports/channel-registry`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async listGovernedProjections() {
    const path = `/api/v1/exports/governed-projections`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getConfidenceLedgerRiskSpendProjection(params) {
    const path = `/api/v1/exports/governed-projections/confidence-ledger-risk-spend`;
    const query = this.buildQuery({
      ["artifact_content_hash"]: this.readWireParam(
        params,
        "artifact_content_hash",
      ),
      ["projection_hash"]: this.readWireParam(params, "projection_hash"),
      ["source_dependency_hash"]: this.readWireParam(
        params,
        "source_dependency_hash",
      ),
      ["source_as_of"]: this.readWireParam(params, "source_as_of"),
      ["projection_rule_version"]: this.readWireParam(
        params,
        "projection_rule_version",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getCycleBoardHealthProjection(params) {
    const path = `/api/v1/exports/governed-projections/cycle-board-health`;
    const query = this.buildQuery({
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getDepthNCycleBoardProjection(params) {
    const path = `/api/v1/exports/governed-projections/depth-n-cycle-board`;
    const query = this.buildQuery({
      ["replay_target"]: this.readWireParam(params, "replay_target"),
      ["artifact_content_hash"]: this.readWireParam(
        params,
        "artifact_content_hash",
      ),
      ["projection_hash"]: this.readWireParam(params, "projection_hash"),
      ["source_dependency_hash"]: this.readWireParam(
        params,
        "source_dependency_hash",
      ),
      ["source_as_of"]: this.readWireParam(params, "source_as_of"),
      ["projection_rule_version"]: this.readWireParam(
        params,
        "projection_rule_version",
      ),
      ["composition_manifest_hash"]: this.readWireParam(
        params,
        "composition_manifest_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getGovernedProjection(params) {
    const path = `/api/v1/exports/governed-projections/${encodeURIComponent(String(this.readWireParam(params, "projection_id", true)))}`;
    const query = this.buildQuery({
      ["payload_schema_version"]: this.readWireParam(
        params,
        "payload_schema_version",
      ),
      ["artifact_content_hash"]: this.readWireParam(
        params,
        "artifact_content_hash",
      ),
      ["projection_hash"]: this.readWireParam(params, "projection_hash"),
      ["source_dependency_hash"]: this.readWireParam(
        params,
        "source_dependency_hash",
      ),
      ["source_as_of"]: this.readWireParam(params, "source_as_of"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async analyzeFabricImpact(params) {
    const path = `/api/v1/fabric/impact`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getFabricQualityBatch(params) {
    const path = `/api/v1/fabric/quality/batch`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getFabricRunReplay(params) {
    const path = `/api/v1/fabric/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/replay`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getFabricSourceScorecards() {
    const path = `/api/v1/fabric/source-scorecards`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getFabricTrustBatch(params) {
    const path = `/api/v1/fabric/trust/batch`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("POST", path, query, params?.body, undefined);
  }

  async runtimeApiHealth() {
    const path = `/api/v1/health`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getLineageBatch(params) {
    const path = `/api/v1/lineage/batch`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getLineage(params) {
    const path = `/api/v1/lineage/${encodeURIComponent(String(this.readWireParam(params, "lineage_id", true)))}`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async exportLineageOpenlineage(params) {
    const path = `/api/v1/lineage/${encodeURIComponent(String(this.readWireParam(params, "lineage_id", true)))}/export/openlineage`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async exportLineageProv(params) {
    const path = `/api/v1/lineage/${encodeURIComponent(String(this.readWireParam(params, "lineage_id", true)))}/export/prov`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async computeMobilityBounds(params) {
    const path = `/api/v1/mobility/bounds`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async estimateMobility(params) {
    const path = `/api/v1/mobility/estimate`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getMobilityReport(params) {
    const path = `/api/v1/mobility/reports/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getMobilityReportBounds(params) {
    const path = `/api/v1/mobility/reports/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/bounds`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getMobilityReportDiagnostics(params) {
    const path = `/api/v1/mobility/reports/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/diagnostics`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async readOrganizationWorkspace() {
    const path = `/api/v1/organization/onboarding`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async readOrganizationOperatorTrial(params) {
    const path = `/api/v1/organization/operator-trials/${encodeURIComponent(String(this.readWireParam(params, "event_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async resolvePublicDecisionAlias(params) {
    const path = `/api/v1/public-decisions/index`;
    const query = this.buildQuery({
      ["alias"]: this.readWireParam(params, "alias", true),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async verifyPublicDecisionRecord(params) {
    const path = `/api/v1/public-decisions/verification`;
    const query = this.buildQuery({
      ["record_id"]: this.readWireParam(params, "record_id", true),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async listRuns(params) {
    const path = `/api/v1/runs`;
    const query = this.buildQuery({
      ["limit"]: this.readWireParam(params, "limit"),
      ["cursor"]: this.readWireParam(params, "cursor"),
      ["q"]: this.readWireParam(params, "q"),
      ["status"]: this.readWireParam(params, "status"),
      ["from_ts"]: this.readWireParam(params, "from_ts"),
      ["to_ts"]: this.readWireParam(params, "to_ts"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunsBatch(params) {
    const path = `/api/v1/runs/batch`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async compareRuns(params) {
    const path = `/api/v1/runs/compare`;
    const query = this.buildQuery({
      ["a"]: this.readWireParam(params, "a", true),
      ["b"]: this.readWireParam(params, "b", true),
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunDetails(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
      ["include_retained_fabric_input_scope"]: this.readWireParam(
        params,
        "include_retained_fabric_input_scope",
      ),
      ["model_input_actions_cursor"]: this.readWireParam(
        params,
        "model_input_actions_cursor",
      ),
      ["model_input_observations_cursor"]: this.readWireParam(
        params,
        "model_input_observations_cursor",
      ),
      ["model_input_page_size"]: this.readWireParam(
        params,
        "model_input_page_size",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async listRunAcquisitionRoutes(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/acquisition-routes`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunAcquisitionRoute(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/acquisition-routes/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async requestRunAcquisitionDecision(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/acquisition-routes/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/decision-request`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async executeRunAcquisitionRoute(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/acquisition-routes/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/execute`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async settleRunAcquisitionModelRevisionTerminal(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/acquisition-routes/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/terminal-custody`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getRunAgents(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/agents`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunAuthorityValues(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/authority-values`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunCandidateAcquisitionExperiment(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/candidate-acquisition-experiment`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async requestRunCandidateAcquisitionExperimentDecision(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/candidate-acquisition-experiment/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/decision-request`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async executeRunCandidateAcquisitionExperiment(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/candidate-acquisition-experiment/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/execute`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async requestRunCandidateAcquisitionExperimentReuseDecision(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/candidate-acquisition-experiment/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/reuse/decision-request`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async executeRunCandidateAcquisitionExperimentReuse(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/candidate-acquisition-experiment/${encodeURIComponent(String(this.readWireParam(params, "route_id", true)))}/reuse/execute`;
    const query = undefined;
    return this.request("POST", path, query, params?.body, undefined);
  }

  async getCaseInspection(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/case-inspection`;
    const query = this.buildQuery({
      ["manifest_artifact_id"]: this.readWireParam(
        params,
        "manifest_artifact_id",
      ),
      ["manifest_schema_version"]: this.readWireParam(
        params,
        "manifest_schema_version",
      ),
      ["paper_projection_rule_version"]: this.readWireParam(
        params,
        "paper_projection_rule_version",
      ),
      ["paper_projection_hash"]: this.readWireParam(
        params,
        "paper_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunCompareCandidates(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/compare-candidates`;
    const query = this.buildQuery({
      ["limit"]: this.readWireParam(params, "limit"),
      ["cursor"]: this.readWireParam(params, "cursor"),
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunCandidateHtePacket(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/decision-packets/${encodeURIComponent(String(this.readWireParam(params, "packet_id", true)))}/candidate-hte`;
    const query = this.buildQuery({
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunDesignWorkspace(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/design-workspace`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunDesignWorkspaceExecutor(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/design-workspace-executor`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunEvidenceContext(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/evidence-context`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunFabricDecisionData(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/fabric-decision-data`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunHumanDecisionEvidenceContent(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/human-decision-evidence/${encodeURIComponent(String(this.readWireParam(params, "artifact_id", true)))}/content`;
    const query = undefined;
    const requestHeaders = new Headers();
    requestHeaders.set(
      "X-PolicyOS-Human-Decision-Exposure",
      String(params["X-PolicyOS-Human-Decision-Exposure"]),
    );
    return this.request(
      "GET",
      path,
      query,
      undefined,
      requestHeaders,
      "arrayBuffer",
    );
  }

  async getRunHumanDecisionGate(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/human-decision-gate`;
    const query = this.buildQuery({
      ["source_kind"]: this.readWireParam(params, "source_kind", true),
      ["source_ref"]: this.readWireParam(params, "source_ref"),
      ["production_packet_ref"]: this.readWireParam(
        params,
        "production_packet_ref",
      ),
      ["decision_request_ref"]: this.readWireParam(
        params,
        "decision_request_ref",
      ),
      ["principal_binding_ref"]: this.readWireParam(
        params,
        "principal_binding_ref",
      ),
      ["reviewer_separation_ref"]: this.readWireParam(
        params,
        "reviewer_separation_ref",
      ),
      ["presentation_contract_ref"]: this.readWireParam(
        params,
        "presentation_contract_ref",
      ),
      ["exposure_session_ref"]: this.readWireParam(
        params,
        "exposure_session_ref",
      ),
      ["basis_digest"]: this.readWireParam(params, "basis_digest"),
      ["action_kind"]: this.readWireParam(params, "action_kind"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunHumanDecisionPositions(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/human-decision-positions`;
    const query = this.buildQuery({
      ["case_id"]: this.readWireParam(params, "case_id", true),
      ["framing_revision_id"]: this.readWireParam(
        params,
        "framing_revision_id",
        true,
      ),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
        true,
      ),
      ["framing_frame_id"]: this.readWireParam(
        params,
        "framing_frame_id",
        true,
      ),
      ["framing_scope_ref"]: this.readWireParam(
        params,
        "framing_scope_ref",
        true,
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunHumanDecisionRecord(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/human-decisions`;
    const query = this.buildQuery({
      ["record_ref"]: this.readWireParam(params, "record_ref", true),
      ["manifest_profile_sha256"]: this.readWireParam(
        params,
        "manifest_profile_sha256",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async createRunHumanDecision(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/human-decisions`;
    const query = undefined;
    const requestHeaders = new Headers();
    requestHeaders.set(
      "X-PolicyOS-Human-Decision-Exposure",
      String(params["X-PolicyOS-Human-Decision-Exposure"]),
    );
    return this.request("POST", path, query, params?.body, requestHeaders);
  }

  async getRunHumanDecisionReviewEffectiveness(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/human-decisions/review-effectiveness`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunLineage(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/lineage`;
    const query = this.buildQuery({
      ["root_artifact_id"]: this.readWireParam(params, "root_artifact_id"),
      ["max_depth"]: this.readWireParam(params, "max_depth"),
      ["max_nodes"]: this.readWireParam(params, "max_nodes"),
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunMethodMetricComparison(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/method-metric-comparison`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunMethodMetrics(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/method-metrics`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunCounterfactualMetrics(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/metrics`;
    const query = this.buildQuery({
      ["scenario_id"]: this.readWireParam(params, "scenario_id", true),
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["regime_shift_forecast_bundle_ref"]: this.readWireParam(
        params,
        "regime_shift_forecast_bundle_ref",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunModelInputUseN5Result(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/model-input-use/${encodeURIComponent(String(this.readWireParam(params, "job_id", true)))}/n5-result`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunNodes(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/nodes`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunPaper(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/paper`;
    const query = this.buildQuery({
      ["manifest_artifact_id"]: this.readWireParam(
        params,
        "manifest_artifact_id",
      ),
      ["manifest_schema_version"]: this.readWireParam(
        params,
        "manifest_schema_version",
      ),
      ["paper_projection_rule_version"]: this.readWireParam(
        params,
        "paper_projection_rule_version",
      ),
      ["paper_projection_hash"]: this.readWireParam(
        params,
        "paper_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunPredictiveCalibration(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/predictive-calibration`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async readPublicDecisionIssuanceRefusals(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/public-verification-record`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunQuantities(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/quantities`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async listRunScenarios(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/scenarios`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
      ["regime_shift_forecast_bundle_ref"]: this.readWireParam(
        params,
        "regime_shift_forecast_bundle_ref",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunTimeline(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/timeline`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunWorkflow(params) {
    const path = `/api/v1/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/workflow`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getScenarioManifest(params) {
    const path = `/api/v1/scenarios/${encodeURIComponent(String(this.readWireParam(params, "scenario_id", true)))}`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getScenarioCapabilities(params) {
    const path = `/api/v1/scenarios/${encodeURIComponent(String(this.readWireParam(params, "scenario_id", true)))}/capabilities`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["t"]: this.readWireParam(params, "t"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["regime_shift_forecast_bundle_ref"]: this.readWireParam(
        params,
        "regime_shift_forecast_bundle_ref",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getTemporalCapabilities(params) {
    const path = `/api/v1/temporal/capabilities`;
    const query = this.buildQuery({
      ["run_id"]: this.readWireParam(params, "run_id"),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async getRunEpochStaleness(params) {
    const path = `/api/v1/temporal/runs/${encodeURIComponent(String(this.readWireParam(params, "run_id", true)))}/epoch-staleness`;
    const query = this.buildQuery({
      ["valid_at"]: this.readWireParam(params, "valid_at"),
      ["tx_at"]: this.readWireParam(params, "tx_at"),
      ["branch"]: this.readWireParam(params, "branch"),
      ["snapshot_id"]: this.readWireParam(params, "snapshot_id"),
      ["scenario_id"]: this.readWireParam(params, "scenario_id"),
      ["export_projection_hash"]: this.readWireParam(
        params,
        "export_projection_hash",
      ),
    });
    return this.request("GET", path, query, undefined, undefined);
  }

  async health() {
    const path = `/health`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }

  async ready() {
    const path = `/ready`;
    const query = undefined;
    return this.request("GET", path, query, undefined, undefined);
  }
}
