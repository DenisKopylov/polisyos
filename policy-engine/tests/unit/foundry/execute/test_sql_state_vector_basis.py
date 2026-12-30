from __future__ import annotations

from types import SimpleNamespace

import pytest

from polisyos.core.contracts.foundry import FoundryInputBindingRule, FoundryInputBindingsRef
from polisyos.foundry.execute import api as execute_api


def _binding_rule() -> FoundryInputBindingRule:
    return FoundryInputBindingRule(
        binding_id="income",
        source_path="income",
        target_slot_id="agents.income",
        entity_id_source_path="agent_id",
    )


def _bindings_ref() -> FoundryInputBindingsRef:
    return FoundryInputBindingsRef(
        artifact_id="sha256:" + "a" * 64,
        kind="foundry.input_bindings",
        media_type="application/json",
    )


def _staging_bindings() -> SimpleNamespace:
    return SimpleNamespace(
        schema_version="1.1",
        registered_sql_admission_ref=object(),
        resolved_binding_manifest_ref=None,
        rules=(_binding_rule(),),
    )


def _selected_bindings() -> SimpleNamespace:
    return SimpleNamespace(
        schema_version="1.3",
        registered_sql_admission_ref=object(),
        resolved_binding_manifest_ref=object(),
        rules=(_binding_rule(),),
    )


def _v5_manifest(*, source_path: str = "income") -> SimpleNamespace:
    return SimpleNamespace(
        schema_version="5.0",
        sql_state_vectors=(
            SimpleNamespace(
                binding_id="income",
                source_path=source_path,
                entity_id_source_path="agent_id",
            ),
        ),
    )


def test_execute_refuses_keyed_sql_staging_before_state_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        execute_api, "load_input_bindings", lambda _store, _ref: _staging_bindings()
    )
    request = SimpleNamespace(
        input_bindings_ref=_bindings_ref(),
        return_selected_profile=True,
        feedback_config_ref=None,
    )

    with pytest.raises(
        execute_api.ExecutionSourceAdmissionRefusal,
        match="^execution_source_registered_sql_state_vector_selection_required$",
    ):
        execute_api._resolve_state_snapshot(object(), request)


@pytest.mark.parametrize("bounded", [False, True])
def test_execution_source_refuses_keyed_staging_for_both_readers(bounded: bool) -> None:
    with pytest.raises(
        execute_api.ExecutionSourceAdmissionRefusal,
        match="^execution_source_registered_sql_state_vector_selection_required$",
    ):
        execute_api._require_registered_sql_state_vector_execution_selection(
            _staging_bindings(),
            object(),
            read_session=object() if bounded else None,
        )


@pytest.mark.parametrize("bounded", [False, True])
def test_execution_source_accepts_only_the_selected_v5_sql_vector_profile(
    monkeypatch: pytest.MonkeyPatch,
    bounded: bool,
) -> None:
    selected_manifest = _v5_manifest()
    monkeypatch.setattr(
        execute_api,
        "_read_typed_model",
        lambda _model, _store, _ref, *, read_session: selected_manifest,
    )

    execute_api._require_registered_sql_state_vector_execution_selection(
        _selected_bindings(),
        object(),
        read_session=object() if bounded else None,
    )


def test_execution_source_refuses_v5_manifest_that_does_not_select_exact_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        execute_api,
        "_read_typed_model",
        lambda _model, _store, _ref, *, read_session: _v5_manifest(source_path="other"),
    )

    with pytest.raises(
        execute_api.ExecutionSourceAdmissionRefusal,
        match="^execution_source_registered_sql_state_vector_selection_required$",
    ):
        execute_api._require_registered_sql_state_vector_execution_selection(
            _selected_bindings(), object(), read_session=None
        )


def test_execution_source_refuses_duplicate_keyed_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        execute_api,
        "_read_typed_model",
        lambda _model, _store, _ref, *, read_session: _v5_manifest(),
    )
    duplicate_rules = _selected_bindings()
    duplicate_rules.rules = (_binding_rule(), _binding_rule())

    with pytest.raises(
        execute_api.ExecutionSourceAdmissionRefusal,
        match="^execution_source_registered_sql_state_vector_selection_required$",
    ):
        execute_api._require_registered_sql_state_vector_execution_selection(
            duplicate_rules, object(), read_session=None
        )
