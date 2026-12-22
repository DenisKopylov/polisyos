"""Keep boundary SKG priors bound to selected typed L2 source entries."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from polisyos.pdc import SkgCausalPriorRef, world_model_record_content_hash
from polisyos.runtime.quality import credal_reference, substrate_registry
from polisyos.runtime.quality.generation_cycle import _build_boundary_world_model_record
from polisyos.runtime.quality.substrate_registry import (
    DEFAULT_L2_SCHOLAR_KG_PATH,
    SubstrateCoverage,
    SubstrateLayer,
    SubstrateRegistration,
    SubstrateRegistry,
    SubstrateRegistryEntry,
    SubstrateSchemaRegime,
    SubstrateTrustTier,
    build_substrate_registry,
    build_substrate_registry_entry,
    default_substrate_catalog_paths,
    load_l5_catalog_authority,
)
from polisyos.runtime.quality.world_model_record import WorldModelRecord, WorldModelRecordError
from tests._helpers.controlled_candidate_profile import (
    _problem,
    _seed_controlled_selected_skg_source,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_READINESS = "production_data_root_manifest.readiness"
_ACTUAL_STORE = "l2.duckdb.real_store.table_coverage"


def _l2_entry(
    *,
    source_id: str,
    coverage_kind: str,
    identification_mode: str,
) -> SubstrateRegistryEntry:
    """Build one content-addressed L2 registration through the registry owner."""
    data_version = f"{source_id}:v1"
    registration = SubstrateRegistration(
        source_id=source_id,
        family_id="l2_scholar_kg_causal_priors_transport",
        layer=SubstrateLayer.L2,
        coverage=SubstrateCoverage(
            coverage_score=0.74,
            coverage_kind=coverage_kind,
            coverage_rule_ref=f"{source_id}#coverage",
            dataset_count=1,
            metric_binding_count=3,
            observation_count=7,
        ),
        trust_tier=SubstrateTrustTier(
            tier="derived_proxy",
            trust_cap=0.5,
            trust_multiplier=0.6,
            min_coverage=0.0,
            max_coverage=1.0,
            authority_ref=f"{source_id}#trust",
        ),
        identification_mode=identification_mode,
        schema_regime=SubstrateSchemaRegime(
            schema_regime_id=f"{source_id}.schema.v1",
            authority_ref=f"{source_id}#schema",
            source_version=data_version,
        ),
        data_version=data_version,
        snapshot_id=f"{source_id}:snapshot",
        source_snapshot_id=f"{source_id}:source-snapshot",
        provenance_refs=(f"{source_id}#provenance",),
        authority_refs=(f"{source_id}#authority",),
    )
    return build_substrate_registry_entry(registration)


def _readiness_entry_before(
    *actual_entries: SubstrateRegistryEntry,
) -> SubstrateRegistryEntry:
    """Select a readiness entry whose hash sorts before every actual L2 row."""
    actual_hashes = tuple(entry.entry_content_hash for entry in actual_entries)
    for index in range(64):
        readiness = _l2_entry(
            source_id=f"production_data:scholar_bundle_{index}",
            coverage_kind=_READINESS,
            identification_mode="scholarly_prior_not_direct_identification",
        )
        if readiness.entry_content_hash < min(actual_hashes):
            return readiness
    raise AssertionError("lower_hash_readiness_registration_not_found")


def _registry(*entries: SubstrateRegistryEntry) -> SubstrateRegistry:
    return build_substrate_registry(
        entries,
        producer_ref="tests.unit.runtime.quality.test_boundary_skg_source_selection",
        source_catalog_refs=("fixture://boundary-substrate-registry",),
    )


def _boundary_world(
    registry: SubstrateRegistry,
    selected_hashes: tuple[str, ...],
    *,
    repo_root: Path | None = None,
) -> WorldModelRecord:
    return _build_boundary_world_model_record(
        repo_root=repo_root or _REPO_ROOT,
        problem=_problem("boundary_skg_source_selection"),
        outcome="firm_survival",
        policy_slot_ids=("firm_survival",),
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
    )


def test_manifest_readiness_entry_does_not_become_an_skg_prior() -> None:
    readiness = _l2_entry(
        source_id="production_data:scholar_bundle",
        coverage_kind=_READINESS,
        identification_mode="scholarly_prior_not_direct_identification",
    )
    registry = _registry(readiness)

    with pytest.raises(WorldModelRecordError) as raised:
        _boundary_world(registry, (readiness.entry_content_hash,))

    assert raised.value.code == "boundary_skg_source_not_established"


def test_actual_store_prior_is_selected_without_truncating_registry_census() -> None:
    actual = _l2_entry(
        source_id="l2_scholar_kg:scholar_knowledge.duckdb",
        coverage_kind=_ACTUAL_STORE,
        identification_mode="credal_interval_prior",
    )
    readiness = _readiness_entry_before(actual)
    registry = _registry(readiness, actual)
    selected_hashes = tuple(entry.entry_content_hash for entry in registry.entries)
    record = _boundary_world(registry, selected_hashes)

    assert readiness.entry_content_hash < actual.entry_content_hash
    assert record.skg_causal_prior_ref.skg_snapshot_ref == actual.provenance_refs[0]
    assert record.skg_causal_prior_ref.skg_version_id == actual.data_version
    assert record.skg_causal_prior_ref.source_data_snapshot_id == actual.source_snapshot_id
    assert record.data_forge_binding_ref.read_api_identity == readiness.source_id
    assert record.data_forge_binding_ref.snapshot_ref == readiness.provenance_refs[0]
    assert record.substrate_registry_ref.content_hash == registry.content_hash
    assert {
        item.entry_content_hash for item in record.substrate_registry_ref.resolved_entries
    } == set(selected_hashes)
    assert record.fabric_world_ref.content_query_row_count == len(selected_hashes)


def test_actual_store_prior_precedes_a_lower_hash_custom_candidate_prior() -> None:
    actual = _l2_entry(
        source_id="l2_scholar_kg:scholar_knowledge.duckdb",
        coverage_kind=_ACTUAL_STORE,
        identification_mode="credal_interval_prior",
    )
    for index in range(64):
        custom = _l2_entry(
            source_id=f"custom_candidate_prior:{index}",
            coverage_kind="controlled_synthetic_prior",
            identification_mode="not_established",
        )
        if custom.entry_content_hash < actual.entry_content_hash:
            break
    assert custom.entry_content_hash < actual.entry_content_hash
    registry = _registry(custom, actual)
    selected = tuple(entry.entry_content_hash for entry in registry.entries)

    record = _boundary_world(registry, selected)

    assert record.skg_causal_prior_ref.skg_snapshot_ref == actual.provenance_refs[0]
    assert record.data_forge_binding_ref.snapshot_ref == custom.provenance_refs[0]
    assert {
        item.entry_content_hash for item in record.substrate_registry_ref.resolved_entries
    } == set(selected)


def test_multiple_custom_candidate_priors_do_not_create_an_arbitrary_fallback() -> None:
    custom = tuple(
        _l2_entry(
            source_id=f"custom_candidate_prior:{index}",
            coverage_kind="controlled_synthetic_prior",
            identification_mode="not_established",
        )
        for index in range(2)
    )
    registry = _registry(*custom)

    with pytest.raises(WorldModelRecordError) as raised:
        _boundary_world(registry, tuple(entry.entry_content_hash for entry in registry.entries))

    assert raised.value.code == "boundary_skg_source_ambiguous"


def test_multiple_selected_actual_store_priors_are_ambiguous() -> None:
    actual_a = _l2_entry(
        source_id="l2_scholar_kg:scholar_knowledge_a.duckdb",
        coverage_kind=_ACTUAL_STORE,
        identification_mode="credal_interval_prior",
    )
    actual_b = _l2_entry(
        source_id="l2_scholar_kg:scholar_knowledge_b.duckdb",
        coverage_kind=_ACTUAL_STORE,
        identification_mode="credal_interval_prior",
    )
    readiness = _readiness_entry_before(actual_a, actual_b)
    registry = _registry(readiness, actual_a, actual_b)
    selected_hashes = tuple(entry.entry_content_hash for entry in registry.entries)

    with pytest.raises(WorldModelRecordError) as raised:
        _boundary_world(registry, selected_hashes)

    assert raised.value.code == "boundary_skg_source_ambiguous"


def test_unselected_actual_store_entry_is_not_borrowed_from_full_registry() -> None:
    actual = _l2_entry(
        source_id="l2_scholar_kg:scholar_knowledge.duckdb",
        coverage_kind=_ACTUAL_STORE,
        identification_mode="credal_interval_prior",
    )
    readiness = _readiness_entry_before(actual)
    registry = _registry(readiness, actual)

    with pytest.raises(WorldModelRecordError) as raised:
        _boundary_world(registry, (readiness.entry_content_hash,))

    assert raised.value.code == "boundary_skg_source_not_established"


def test_one_explicit_custom_l2_prior_remains_a_candidate_input() -> None:
    custom = _l2_entry(
        source_id="lane0:l2_causal_prior_candidate",
        coverage_kind="lane0.causal_claim_coverage",
        identification_mode="causal_prior_candidate",
    )
    registry = _registry(custom)
    record = _boundary_world(registry, (custom.entry_content_hash,))

    assert record.skg_causal_prior_ref.skg_snapshot_ref == custom.provenance_refs[0]
    assert record.skg_causal_prior_ref.skg_version_id == custom.data_version
    assert record.skg_causal_prior_ref.source_data_snapshot_id == custom.source_snapshot_id
    assert record.substrate_registry_ref.resolved_entries[0].entry_content_hash == (
        custom.entry_content_hash
    )


def _rehash_world(
    world: WorldModelRecord,
    *,
    skg_prior: SkgCausalPriorRef | None = None,
    substrate_registry_ref: object | None = None,
) -> WorldModelRecord:
    """Rehash a copied test WMR after changing one selected-source binding."""
    updates: dict[str, object] = {}
    if skg_prior is not None:
        updates["skg_causal_prior_ref"] = skg_prior
    if substrate_registry_ref is not None:
        updates["substrate_registry_ref"] = substrate_registry_ref
    changed = world.model_copy(update=updates)
    content_hash = world_model_record_content_hash(changed)
    changed = changed.model_copy(
        update={
            "content_hash": content_hash,
            "world_model_record_id": (
                "world_model_record_" + content_hash.removeprefix("sha256:")[:16]
            ),
        }
    )
    return WorldModelRecord.model_validate(changed.model_dump(mode="python"))


def test_portable_boundary_wmr_reads_only_its_selected_actual_skg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bind a portable boundary WMR ref to its exact selected SKG bytes and version."""
    from polisyos.data_forge.domains.academic.knowledge import skg_versioning
    from polisyos.data_forge.read_api.academic import SKGQuery

    root = (tmp_path / "selected-owner").resolve()
    root.mkdir()
    generated = _seed_controlled_selected_skg_source(
        tmp_path,
        recorded_problem=_problem("fresh_boundary_skg_source"),
        source_root=root / "fresh-synthetic-source",
    )
    selected_db = root / DEFAULT_L2_SCHOLAR_KG_PATH
    selected_db.parent.mkdir(parents=True, exist_ok=True)
    # Reuse the helper's tiny, fresh owner-built SKG bytes at the canonical path.
    shutil.copyfile(generated.db_path, selected_db)

    # The L5 value is read from the real owner; only its loader is replaced for
    # the temporary root, which deliberately contains no production catalog or L3 DB.
    l5 = load_l5_catalog_authority(
        default_substrate_catalog_paths(_REPO_ROOT),
        repo_root=_REPO_ROOT,
    )
    entries = substrate_registry._entries_from_l2_l3_knowledge_substrates(root, l5=l5)
    assert len(entries) == 1
    entry = entries[0]
    assert entry.layer is SubstrateLayer.L2
    assert entry.coverage.coverage_kind == _ACTUAL_STORE
    registry = build_substrate_registry(
        entries,
        producer_ref="tests.unit.runtime.quality.test_boundary_skg_source_selection",
        source_catalog_refs=(entry.authority_refs[0],),
    )

    def supply_selected_registry(
        repo_root: Path,
        **_kwargs: object,
    ) -> SubstrateRegistry:
        assert Path(repo_root).resolve() == root
        return registry

    monkeypatch.setattr(
        substrate_registry,
        "build_substrate_registry_from_existing_catalogs",
        supply_selected_registry,
    )
    world = _boundary_world(
        registry,
        (entry.entry_content_hash,),
        repo_root=root,
    )
    original_hash = world.content_hash
    original_portable_ref = world.skg_causal_prior_ref.skg_snapshot_ref
    assert original_portable_ref == entry.provenance_refs[0]
    assert original_portable_ref.startswith("repo://")

    query = SKGQuery(db_path=selected_db, index_dir=selected_db.parent / "index")
    try:
        version_id = query.latest_skg_version_id()
        assert version_id is not None
        expected_source_ref = query.skg_snapshot_ref(version_id=version_id)
    finally:
        query.close()
    assert str(version_id) == entry.data_version
    assert expected_source_ref is not None

    active_source = substrate_registry.resolve_catalog_serving_source(
        root,
        selection=None,
        requested_profile=None,
    )
    assert active_source.source_owner_root is None
    with (
        substrate_registry.catalog_serving_source_scope(active_source),
        credal_reference._prepared_l2_source(root, world) as selected,
    ):
        assert selected is not None
        assert selected.profile.selection_owner == "world_model_record.skg_causal_prior_ref"
        assert selected.profile.source_snapshot_ref == expected_source_ref
        assert selected.profile.source_snapshot_ref.startswith("duckdb://")
        assert selected.profile.skg_causal_prior_ref == world.skg_causal_prior_ref
        assert selected.profile.world_model_record_content_hash == original_hash
        assert selected.profile.source_snapshot_sha256 == hashlib.sha256(
            selected_db.read_bytes()
        ).hexdigest()
        assert selected.version == entry.data_version

    assert world.content_hash == original_hash
    assert world.skg_causal_prior_ref.skg_snapshot_ref == original_portable_ref

    unselected_readiness = _l2_entry(
        source_id="production_data:unselected_scholar_bundle",
        coverage_kind=_READINESS,
        identification_mode="scholarly_prior_not_direct_identification",
    )
    mismatch_registry = build_substrate_registry(
        (*entries, unselected_readiness),
        producer_ref=registry.producer_ref,
        source_catalog_refs=registry.source_catalog_refs,
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(
            substrate_registry,
            "build_substrate_registry_from_existing_catalogs",
            lambda _repo_root, **_kwargs: mismatch_registry,
        )
        with (
            pytest.raises(WorldModelRecordError) as raised,
            credal_reference._prepared_l2_source(root, world),
        ):
            pytest.fail("a full-registry mismatch must be refused before source read")
    assert raised.value.code == "boundary_skg_registry_mismatch"

    selected_rows = world.substrate_registry_ref.resolved_entries
    assert len(selected_rows) == 1
    forged_row = selected_rows[0].model_copy(
        update={"data_version": str(int(entry.data_version) + 1)}
    )
    forged_registry_ref = world.substrate_registry_ref.model_copy(
        update={"resolved_entries": (forged_row,)}
    )
    forged_selection = _rehash_world(world, substrate_registry_ref=forged_registry_ref)
    with (
        pytest.raises(WorldModelRecordError) as raised,
        credal_reference._prepared_l2_source(root, forged_selection),
    ):
        pytest.fail("a forged resolved-row version must be refused")
    assert raised.value.code == "boundary_skg_selected_source_mismatch"

    mismatched_prior = _rehash_world(
        world,
        skg_prior=world.skg_causal_prior_ref.model_copy(
            update={"skg_version_id": str(int(entry.data_version) + 1)}
        ),
    )
    with (
        pytest.raises(WorldModelRecordError) as raised,
        credal_reference._prepared_l2_source(root, mismatched_prior),
    ):
        pytest.fail("a WMR prior version mismatch must be refused")
    assert raised.value.code == "boundary_skg_selected_source_mismatch"

    unrelated_db = root / "unrelated" / "other-skg.duckdb"
    unrelated_db.parent.mkdir(parents=True)
    shutil.copyfile(selected_db, unrelated_db)
    unrelated_ref = (
        "repo://" + unrelated_db.relative_to(root).as_posix() + "#table_counts"
    )
    unrelated_selection = _rehash_world(
        world,
        skg_prior=world.skg_causal_prior_ref.model_copy(
            update={"skg_snapshot_ref": unrelated_ref}
        ),
    )
    with (
        pytest.raises(WorldModelRecordError) as raised,
        credal_reference._prepared_l2_source(root, unrelated_selection),
    ):
        pytest.fail("an unrelated repo URI must not fall back to the selected source")
    assert raised.value.code == "skg_prior_ref_unresolved"

    monkeypatch.setattr(
        skg_versioning,
        "_HISTORICAL_SNAPSHOT_SHA256",
        hashlib.sha256(selected_db.read_bytes()).hexdigest(),
        raising=False,
    )
    with (
        pytest.raises(ValueError, match="confidence_layer_vintage"),
        credal_reference._prepared_l2_source(root, world),
    ):
        pytest.fail("historical confidence must be refused before source-profile creation")
