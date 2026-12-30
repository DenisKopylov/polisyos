"""Exercise the D82 source guard with positive and corrupt-input controls."""

from tools.quality.validation import check_resource_limit_ownership as checker


def test_source_guard_accepts_one_shared_owner_and_real_consumers() -> None:
    report = checker.analyse_sources(checker._fixture())

    assert report["status"] == "pass"


def test_source_guard_rejects_new_setting_and_duplicate_route_limit() -> None:
    sources = checker._fixture()
    sources[checker.AUTHZ] += (
        '\nimport os\ndef alternate(): return os.environ["POLISYOS_RUNTIME_AUTHZ_BODY_BYTES"]\n'
    )
    sources[checker.ROUTE] = sources[checker.ROUTE].replace(
        "le=ARTIFACT_PREVIEW_MAX_BYTES", "le=9000000"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "resource_setting_bypasses_owner" in codes
    assert "preview_route_limit_drift" in codes


def test_source_guard_rejects_silent_preview_cut_and_mutation_limit_removal() -> None:
    sources = checker._fixture()
    sources[checker.INSPECTOR] = sources[checker.INSPECTOR].replace(
        "truncated=truncated", "truncated=False"
    )
    sources[checker.MUTATION_POLICY] = sources[checker.MUTATION_POLICY].replace(
        "max_bytes=mutation_record_limit()", "max_bytes=67108864"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "preview_truncation_not_propagated" in codes
    assert "mutation_limits_not_consumed" in codes or "mutation_limit_flow_drift" in codes


def test_source_guard_rejects_removed_truncation_contract_or_dashboard_signal() -> None:
    sources = checker._fixture()
    sources[checker.RUNTIME_CONTRACTS] = sources[checker.RUNTIME_CONTRACTS].replace(
        "    truncated: bool\n", ""
    )
    sources[checker.DASHBOARD] = sources[checker.DASHBOARD].replace(
        "content.truncated", "content.size_bytes"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "preview_truncation_contract_missing" in codes
    assert "preview_dashboard_hides_truncation" in codes


def test_source_guard_rejects_raw_byte_and_json_structure_cap_bypass() -> None:
    sources = checker._fixture()
    sources[checker.ROUTE] = sources[checker.ROUTE].replace(
        "max_member_bytes=limit", "max_member_bytes=unbounded"
    )
    sources[checker.ROUTE] = sources[checker.ROUTE].replace(
        "depth, elements = raw_json_structure_limits()", "depth, elements = (999, 999)"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "raw_semantic_admission_flow_drift" in codes
    assert "raw_json_structure_profile_not_consumed" in codes


def test_source_guard_rejects_staging_and_mutation_reservation_owner_bypass() -> None:
    sources = checker._fixture()
    sources[checker.TEMPORARY_EGRESS] = sources[checker.TEMPORARY_EGRESS].replace(
        "staging_bytes = protected_staging_limit()", "staging_bytes = 999"
    )
    sources[checker.MUTATION_POLICY] = sources[checker.MUTATION_POLICY].replace(
        "minimum_free = mutation_minimum_free_bytes()", "minimum_free = 0"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "protected_staging_limit_not_consumed" in codes
    assert "mutation_limit_flow_drift" in codes


def test_source_guard_requires_public_contract_facade_for_limit_consumers() -> None:
    sources = checker._fixture()
    sources[checker.OPENAPI] = sources[checker.OPENAPI].replace(
        "from polisyos.core.contracts import", "from polisyos.core.contracts.resource_policy import"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "openapi_surface_drift" in codes


def test_source_guard_rejects_nl_approval_removal_and_unbounded_admission() -> None:
    sources = checker._fixture()
    sources[checker.LIMITS] = sources[checker.LIMITS].replace(
        "_required_nl_approval(_NL_APPROVED_ITERATIONS_SETTING)", "MAX_NL_ITERATIONS"
    )
    sources[checker.POLICY] = sources[checker.POLICY].replace(
        "JSON_SAFE_INTEGER_MAX=9007199254740991", "JSON_SAFE_INTEGER_MAX=256"
    )
    sources[checker.REQUESTS] = sources[checker.REQUESTS].replace(
        "le=JSON_SAFE_INTEGER_MAX", "le=MAX_NL_ITERATIONS"
    )
    sources[checker.RUN_LIFECYCLE] = sources[checker.RUN_LIFECYCLE].replace(
        "require_nl_request_within_edition(request.max_iterations, request.max_parallel_models)",
        "pass",
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "resource_setting_inventory_drift" in codes
    assert "nl_edition_approval_or_replay_drift" in codes
    assert "request_contract_limit_drift" in codes
    assert "nl_launch_admission_gate_missing" in codes
    assert "request_wire_integer_bound_drift" in codes


def test_source_guard_rejects_removed_nl_resume_limit_reads_with_owner_names_retained() -> None:
    sources = checker._fixture()
    owner = sources[checker.LIMITS]
    assert checker.analyse_sources(sources)["status"] == "pass"

    for call, default, variable, setting in (
        (
            "_configured(_NL_RESUME_HISTORY_WINDOW_SETTING, 2)",
            "2",
            "_NL_RESUME_HISTORY_WINDOW_SETTING",
            "POLISYOS_RUNTIME_NL_RESUME_HISTORY_WINDOW",
        ),
        (
            "_configured(_NL_RESUME_PAGE_SIZE_SETTING, 16)",
            "16",
            "_NL_RESUME_PAGE_SIZE_SETTING",
            "POLISYOS_RUNTIME_NL_RESUME_PAGE_SIZE",
        ),
    ):
        assert checker._is_resource_setting(setting)
        changed = dict(sources)
        changed[checker.LIMITS] = owner.replace(call, default, 1)
        assert changed[checker.LIMITS] != owner
        assert variable in changed[checker.LIMITS]

        issues = checker.analyse_sources(changed)["issues"]
        inventory_drift = next(
            issue for issue in issues if issue["code"] == "resource_setting_inventory_drift"
        )
        assert f"missing=['{setting}']" in inventory_drift["detail"]

    assert checker._is_resource_setting("POLISYOS_RUNTIME_NL_HISTORY_WINDOW")
    assert not checker._is_resource_setting("POLISYOS_RUNTIME_NL_HISTORY")


def test_source_guard_rejects_artifact_profile_and_handoff_limit_bypass() -> None:
    sources = checker._fixture()
    sources[checker.ROUTE] = sources[checker.ROUTE].replace(
        "max_scanned_entries=max_scanned_entries", "max_scanned_entries=100000"
    )
    sources[checker.TEMPORARY_EGRESS] = sources[checker.TEMPORARY_EGRESS].replace(
        "timeout_seconds=timeout", "timeout_seconds=30"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "artifact_profile_limits_not_consumed" in codes
    assert "artifact_handoff_profile_not_consumed" in codes


def test_source_guard_rejects_nl_pipeline_timeout_consumer_bypass() -> None:
    sources = checker._fixture()
    sources[checker.JOB_NL_EXECUTION] = sources[checker.JOB_NL_EXECUTION].replace(
        "timeout_seconds=pipeline_timeout", "timeout_seconds=1800"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "nl_pipeline_timeout_not_consumed" in codes


def test_embedded_controls_cover_migration_and_non_limit_literals() -> None:
    checker.self_test()


def test_source_guard_rejects_constraint_capacity_profile_flow_removal() -> None:
    sources = checker._fixture()
    sources[checker.APP] = sources[checker.APP].replace(
        "constraint_store_capacity_profile=constraint_capacity_profile", ""
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "constraint_capacity_service_flow_drift" in codes

    sources = checker._fixture()
    sources[checker.S2_OPERATION] = sources[checker.S2_OPERATION].replace(
        "constraint_capacity_profile=constraint_capacity_profile", ""
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "constraint_capacity_service_flow_drift" in codes

    sources = checker._fixture()
    sources[checker.LIMITS] = sources[checker.LIMITS].replace(
        "profile_version=expected.profile_version",
        "profile_version=profile.profile_version",
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "constraint_capacity_runtime_owner_drift" in codes

    sources = checker._fixture()
    sources[checker.PDC_DESIGN_SEARCH] = sources[checker.PDC_DESIGN_SEARCH].replace(
        '    if posture_update_count > selected_capacity.effective: raise ValueError("constraint_store_capacity_profile_exceeded")',
        "    if False: pass",
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "constraint_capacity_service_flow_drift" in codes


def test_source_guard_rejects_pdf_extraction_and_replay_profile_removal() -> None:
    sources = checker._fixture()
    sources[checker.PDF_NORMALIZE] = sources[checker.PDF_NORMALIZE].replace(
        "extract_pdf_pages(raw_bytes, profile=profile)", "extract_pdf_pages(raw_bytes)"
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "pdf_capacity_owner_or_producer_flow_drift" in codes

    sources = checker._fixture()
    sources[checker.PDF_LIBRARY] = sources[checker.PDF_LIBRARY].replace(
        "_replay_normalized_document_payload(raw, mime, options, persisted)", "persisted"
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "pdf_capacity_replay_flow_drift" in codes


def test_source_guard_rejects_kref_owner_removal_and_duplicate_setting_read() -> None:
    sources = checker._fixture()
    sources[checker.KREF] = sources[checker.KREF].replace(
        "os.environ.get(_CREDAL_REFERENCE_INDEX_MEMORY_SETTING)", "None"
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "kref_index_memory_owner_or_consumer_drift" in codes
    assert "resource_setting_inventory_drift" in codes

    sources = checker._fixture()
    sources[checker.KREF] += (
        '\ndef duplicate_setting_read(): return os.environ.get("POLISYOS_RUNTIME_KREF_INDEX_MEMORY_BYTES")\n'
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "resource_setting_inventory_drift" in codes


def test_source_guard_rejects_kref_replay_page_budget_removal() -> None:
    sources = checker._fixture()
    sources[checker.KREF] = sources[checker.KREF].replace(
        "os.environ.get(_CREDAL_REPLAY_PAGE_READ_SETTING)", "None"
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "kref_replay_page_read_budget_owner_drift" in codes
    assert "resource_setting_inventory_drift" in codes

    sources = checker._fixture()
    sources[checker.CREDAL_REPLAY] = sources[checker.CREDAL_REPLAY].replace(
        "_read_page(store, ref, limits=read_limits)", "_read_page(store, ref)"
    )
    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}
    assert "kref_replay_page_read_budget_flow_drift" in codes


def test_source_guard_rejects_duplicate_kref_replay_page_budget_read() -> None:
    sources = checker._fixture()
    sources[checker.KREF] += (
        '\ndef duplicate_replay_setting_read(): return os.environ.get("POLISYOS_RUNTIME_KREF_PAGE_READ_BYTES")\n'
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "resource_setting_inventory_drift" in codes


def test_source_guard_requires_one_model_input_page_size_through_storage_and_get() -> None:
    sources = checker._fixture()
    sources[checker.RUNTIME_CONTRACTS] = sources[checker.RUNTIME_CONTRACTS].replace(
        "max_length=MODEL_INPUT_INVENTORY_PAGE_SIZE", "max_length=128", 1
    )
    sources[checker.RUNS_ROUTE] = sources[checker.RUNS_ROUTE].replace(
        "le=MODEL_INPUT_INVENTORY_PAGE_SIZE", "le=128"
    )

    codes = {issue["code"] for issue in checker.analyse_sources(sources)["issues"]}

    assert "model_input_inventory_page_size_flow_drift" in codes


def test_actual_repository_audit_reads_complete_selected_denominator() -> None:
    report = checker.audit_repository()

    assert report["complete_verdict"] is True
    assert report["status"] == "pass", report["issues"]
    assert report["denominator"]["named_owner_consumer_paths"] == len(checker.REQUIRED_PYTHON_PATHS)
    assert report["denominator"]["resource_setting_occurrences_found"] == len(
        checker.RESOURCE_SETTINGS
    )
    assert (
        report["denominator"]["readable_product_python_files"]
        == report["denominator"]["selected_product_python_files"]
    )
