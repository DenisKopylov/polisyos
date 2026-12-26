from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.runtime.quality.policy_package import (
    PolicyPackageChoiceRequest,
    execute_policy_package,
    read_restricted_policy_package_choice,
)
from tests._helpers.policy_package import build_policy_package_case


def test_policy_choice_reopens_one_search_and_refuses_substituted_or_unknown_sources(
    tmp_path: Path,
) -> None:
    case = build_policy_package_case(tmp_path)
    requests = tuple(request for _, request in sorted(case.requests.items()))
    selected_search = requests[0].search_ref
    assert all(request.search_ref == selected_search for request in requests)

    package_refs = tuple(
        execute_policy_package(case.store, request, trust=case.trust) for request in requests
    )
    choice_request = PolicyPackageChoiceRequest(
        search_ref=selected_search,
        package_refs=package_refs,
    )
    choice = read_restricted_policy_package_choice(case.store, choice_request, trust=case.trust)

    assert choice.search_ref == selected_search
    assert choice.missing_candidate_model_pairs == ()
    assert {row.candidate_id for row in choice.candidates} == {
        request.candidate_id for request in requests
    }

    current_profile = selected_search.manifest_profile_sha256
    replacement_profile = "sha256:" + (
        "0" * 64 if current_profile != "sha256:" + "0" * 64 else "f" * 64
    )
    substituted_search = selected_search.model_copy(
        update={"manifest_profile_sha256": replacement_profile}
    )
    missing_view = case.store._manifest_path_for_ref(
        selected_search.artifact_id, replacement_profile
    )
    assert not missing_view.exists()
    with pytest.raises(FileNotFoundError) as missing:
        read_restricted_policy_package_choice(
            case.store,
            choice_request.model_copy(update={"search_ref": substituted_search}),
            trust=case.trust,
        )

    assert missing.value.filename == str(missing_view)
    unknown_candidate = requests[0].model_copy(update={"candidate_id": "not-registered"})
    with pytest.raises(ValueError, match="package_requires_observed_design_search_result"):
        execute_policy_package(case.store, unknown_candidate, trust=case.trust)
