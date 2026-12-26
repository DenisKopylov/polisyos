"""Tests for RunProvenanceDAG — WS4 provenance tracking."""

from __future__ import annotations

import sys
from datetime import datetime

sys.path.insert(0, "src")

from polisyos.ir.analytics.uncertainty import (
    MethodOutputBindingIdentity,
    UncertaintyJoinSource,
    prepare_uncertainty_join,
)
from polisyos.ir.registry.refs import UncertaintyEnvelopeRef
from polisyos.scientist.evidence.provenance.run_dag import RunProvenanceDAG


class _FakeRef:
    """Minimal stand-in for ArtifactRef with an artifact_id attribute."""

    def __init__(self, artifact_id: str) -> None:
        self.artifact_id = artifact_id


class TestEmptyDAG:
    def test_empty_dag(self) -> None:
        dag = RunProvenanceDAG(run_id="run-001")
        graph = dag.finalize()

        # Should contain exactly the system agent
        assert len(graph.agents) == 1
        system_agent_id = "agent:system:run-001"
        assert system_agent_id in graph.agents
        assert graph.agents[system_agent_id].agent_type.value == "system"

        # No activities or entities yet
        assert len(graph.activities) == 0
        assert len(graph.entities) == 0


class TestRecordNodeExecution:
    def test_record_node_execution(self) -> None:
        dag = RunProvenanceDAG(run_id="run-002")
        t0 = datetime(2026, 1, 1, 10, 0, 0)
        t1 = datetime(2026, 1, 1, 10, 5, 0)

        input_ref = _FakeRef("input-artifact-1")
        output_ref = _FakeRef("output-artifact-1")

        dag.record_node_execution(
            alias="data_load",
            node_id="node-abc",
            started_at=t0,
            ended_at=t1,
            input_refs=[input_ref],
            output_refs=[output_ref],
        )

        graph = dag.finalize()

        # Activity should be recorded
        activity_id = "activity:node:run-002:data_load"
        assert activity_id in graph.activities
        act = graph.activities[activity_id]
        assert act.started_at == t0
        assert act.ended_at == t1

        # Input and output entities should be registered
        assert "entity:artifact:input-artifact-1" in graph.entities
        assert "entity:artifact:output-artifact-1" in graph.entities

        # Edges should include usage, generation, derivation, and association
        edge_relations = {(e.source_id, e.target_id, e.relation.value) for e in graph.edges}
        assert (activity_id, "entity:artifact:input-artifact-1", "used") in edge_relations
        assert (
            "entity:artifact:output-artifact-1",
            activity_id,
            "wasGeneratedBy",
        ) in edge_relations

    def test_uncertainty_join_handoff_records_limited_sources(self) -> None:
        def source(index: int) -> UncertaintyJoinSource:
            return UncertaintyJoinSource(
                binding=MethodOutputBindingIdentity(
                    producer_node_id=f"producer.{index}",
                    producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                    producer_method_version="1.0.0",
                    producer_abi_digest=f"abi-{index}",
                    producer_output_slot_id="result",
                    consumer_node_id="consumer.join",
                    consumer_method_fqn="test.method.join@1.0.0",
                    consumer_method_version="1.0.0",
                    consumer_abi_digest="join-abi",
                    consumer_input_slot_id=f"input_{index}",
                ),
                envelope_ref=UncertaintyEnvelopeRef(artifact_id=f"sha256:{index + 1:064x}"),
                envelope_schema_version="1.1",
                sample_size=64,
            )

        handoff = prepare_uncertainty_join((source(0), source(1)))
        dag = RunProvenanceDAG(run_id="run-uncertainty-join")
        now = datetime(2026, 1, 1, 10, 0, 0)

        dag.record_uncertainty_join_handoff("parallel_join", handoff, timestamp=now)

        graph = dag.finalize()
        activity_id = "activity:uncertainty_join:run-uncertainty-join:parallel_join"
        activity = graph.activities[activity_id]
        assert activity.activity_type.value == "aggregation"
        assert activity.parameters["status"] == "limited_unknown_dependence"
        assert activity.parameters["representation"] == "separate_marginals"
        assert (
            "equal_sample_size_does_not_establish_dependence"
            in activity.parameters["limitation_codes"]
        )
        assert len(activity.parameters["source_binding_refs"]) == 2
        assert activity.parameters["joint_record_ref"] is None
        used_entities = {
            edge.target_id
            for edge in graph.edges
            if edge.source_id == activity_id and edge.relation.value == "used"
        }
        assert used_entities == {
            "entity:artifact:" + str(source(0).envelope_ref.artifact_id),
            "entity:artifact:" + str(source(1).envelope_ref.artifact_id),
        }

    def test_uncertainty_join_keeps_selected_profiles_distinct_and_removal_visible(
        self,
    ) -> None:
        shared_artifact_id = "sha256:" + "a" * 64

        def source(
            index: int,
            artifact_id: str,
            profile_digest: str,
        ) -> UncertaintyJoinSource:
            return UncertaintyJoinSource(
                binding=MethodOutputBindingIdentity(
                    producer_node_id=f"producer.{index}",
                    producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                    producer_method_version="1.0.0",
                    producer_abi_digest=f"abi-{index}",
                    producer_output_slot_id="result",
                    consumer_node_id="consumer.join",
                    consumer_method_fqn="test.method.join@1.0.0",
                    consumer_method_version="1.0.0",
                    consumer_abi_digest="join-abi",
                    consumer_input_slot_id=f"input_{index}",
                ),
                envelope_ref=UncertaintyEnvelopeRef(
                    artifact_id=artifact_id,
                    manifest_profile_sha256=profile_digest,
                ),
                envelope_schema_version="1.1",
                sample_size=64,
            )

        first = source(0, shared_artifact_id, "sha256:" + "b" * 64)
        second = source(1, shared_artifact_id, "sha256:" + "c" * 64)
        third = source(2, "sha256:" + "d" * 64, "sha256:" + "e" * 64)
        handoff = prepare_uncertainty_join((first, second, third))
        dag = RunProvenanceDAG(run_id="run-uncertainty-join-profiled")
        dag.record_uncertainty_join_handoff("profiled_join", handoff)

        graph = dag.finalize()
        activity_id = "activity:uncertainty_join:run-uncertainty-join-profiled:profiled_join"
        used_entities = {
            edge.target_id
            for edge in graph.edges
            if edge.source_id == activity_id and edge.relation.value == "used"
        }
        shared_entities = {
            entity_id
            for entity_id in used_entities
            if entity_id.startswith(f"entity:artifact:{shared_artifact_id}:ref:")
        }
        assert len(shared_entities) == 2
        assert {
            graph.entities[entity_id].attributes["manifest_profile_sha256"]
            for entity_id in shared_entities
        } == {
            first.envelope_ref.manifest_profile_sha256,
            second.envelope_ref.manifest_profile_sha256,
        }
        assert graph.activities[activity_id].parameters["status"] == ("limited_unknown_dependence")
        assert graph.activities[activity_id].parameters["joint_record_ref"] is None

        # Remove one profile-bound input while preserving the third branch. The
        # graph must no longer expose the removed profile as a used source.
        reduced_handoff = prepare_uncertainty_join((first, third))
        reduced_dag = RunProvenanceDAG(run_id="run-uncertainty-join-profile-removed")
        reduced_dag.record_uncertainty_join_handoff("profiled_join", reduced_handoff)
        reduced_graph = reduced_dag.finalize()
        reduced_activity_id = (
            "activity:uncertainty_join:run-uncertainty-join-profile-removed:profiled_join"
        )
        reduced_shared_profiles = {
            reduced_graph.entities[edge.target_id].attributes.get("manifest_profile_sha256")
            for edge in reduced_graph.edges
            if edge.source_id == reduced_activity_id
            and edge.relation.value == "used"
            and edge.target_id.startswith(f"entity:artifact:{shared_artifact_id}")
        }
        assert reduced_shared_profiles == {first.envelope_ref.manifest_profile_sha256}

    def test_uncertainty_join_profile_identity_is_stable_across_separate_handoffs(
        self,
    ) -> None:
        shared_artifact_id = "sha256:" + "a" * 64

        def source(index: int, profile_digest: str | None) -> UncertaintyJoinSource:
            return UncertaintyJoinSource(
                binding=MethodOutputBindingIdentity(
                    producer_node_id=f"producer.{index}",
                    producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                    producer_method_version="1.0.0",
                    producer_abi_digest=f"abi-{index}",
                    producer_output_slot_id="result",
                    consumer_node_id="consumer.join",
                    consumer_method_fqn="test.method.join@1.0.0",
                    consumer_method_version="1.0.0",
                    consumer_abi_digest="join-abi",
                    consumer_input_slot_id=f"input_{index}",
                ),
                envelope_ref=UncertaintyEnvelopeRef(
                    artifact_id=shared_artifact_id,
                    manifest_profile_sha256=profile_digest,
                ),
                envelope_schema_version="1.1",
                sample_size=64,
            )

        profile_a = "sha256:" + "b" * 64
        profile_b = "sha256:" + "c" * 64
        first = source(0, profile_a)
        second = source(1, profile_b)
        supporting = UncertaintyJoinSource(
            binding=MethodOutputBindingIdentity(
                producer_node_id="producer.supporting",
                producer_method_fqn="test.method.supporting@1.0.0",
                producer_method_version="1.0.0",
                producer_abi_digest="abi-supporting",
                producer_output_slot_id="result",
                consumer_node_id="consumer.join",
                consumer_method_fqn="test.method.join@1.0.0",
                consumer_method_version="1.0.0",
                consumer_abi_digest="join-abi",
                consumer_input_slot_id="input-supporting",
            ),
            envelope_ref=UncertaintyEnvelopeRef(
                artifact_id="sha256:" + "d" * 64,
                manifest_profile_sha256="sha256:" + "e" * 64,
            ),
            envelope_schema_version="1.1",
            sample_size=64,
        )

        dag = RunProvenanceDAG(run_id="run-uncertainty-join-sequential-profiles")
        profileless = source(3, None)
        for alias, selected_source in (
            ("profile_a", first),
            ("profile_b", second),
            ("profileless", profileless),
        ):
            handoff = prepare_uncertainty_join((selected_source, supporting))
            dag.record_uncertainty_join_handoff(alias, handoff)

        graph = dag.finalize()
        selected_entities: dict[str, str] = {}
        for alias, profile_digest in (
            ("profile_a", profile_a),
            ("profile_b", profile_b),
            ("profileless", None),
        ):
            activity_id = (
                f"activity:uncertainty_join:run-uncertainty-join-sequential-profiles:{alias}"
            )
            used_shared_entities = {
                edge.target_id
                for edge in graph.edges
                if edge.source_id == activity_id
                and edge.relation.value == "used"
                and edge.target_id.startswith(f"entity:artifact:{shared_artifact_id}:")
            }
            if profile_digest is None:
                entity_id = f"entity:artifact:{shared_artifact_id}"
            else:
                assert len(used_shared_entities) == 1
                entity_id = next(iter(used_shared_entities))
            assert entity_id in {
                edge.target_id
                for edge in graph.edges
                if edge.source_id == activity_id and edge.relation.value == "used"
            }
            selected_entities[alias] = entity_id
            assert graph.entities[entity_id].attributes.get("manifest_profile_sha256") == (
                profile_digest
            )
            assert graph.activities[activity_id].parameters["status"] == (
                "limited_unknown_dependence"
            )
            assert graph.activities[activity_id].parameters["joint_record_ref"] is None

        assert selected_entities["profile_a"] != selected_entities["profile_b"]
        assert selected_entities["profileless"] not in {
            selected_entities["profile_a"],
            selected_entities["profile_b"],
        }

    def test_profiled_artifact_identity_connects_node_join_and_governance_edges(self) -> None:
        selected_ref = UncertaintyEnvelopeRef(
            artifact_id="sha256:" + "a" * 64,
            manifest_profile_sha256="sha256:" + "b" * 64,
        )
        supporting_ref = UncertaintyEnvelopeRef(artifact_id="sha256:" + "c" * 64)

        def source(index: int, envelope_ref: UncertaintyEnvelopeRef) -> UncertaintyJoinSource:
            return UncertaintyJoinSource(
                binding=MethodOutputBindingIdentity(
                    producer_node_id=f"producer.{index}",
                    producer_method_fqn=f"test.method.producer_{index}@1.0.0",
                    producer_method_version="1.0.0",
                    producer_abi_digest=f"abi-{index}",
                    producer_output_slot_id="result",
                    consumer_node_id="consumer.join",
                    consumer_method_fqn="test.method.join@1.0.0",
                    consumer_method_version="1.0.0",
                    consumer_abi_digest="join-abi",
                    consumer_input_slot_id=f"input_{index}",
                ),
                envelope_ref=envelope_ref,
                envelope_schema_version="1.1",
                sample_size=64,
            )

        started_at = datetime(2026, 1, 1, 10, 0, 0)
        dag = RunProvenanceDAG(run_id="run-uncertainty-join-cross-path")
        dag.record_node_execution(
            alias="producer",
            node_id="producer.0",
            started_at=started_at,
            ended_at=started_at,
            output_refs=[selected_ref],
        )
        dag.record_node_execution(
            alias="consumer",
            node_id="consumer.join",
            started_at=started_at,
            ended_at=started_at,
            input_refs=[selected_ref],
        )
        dag.record_uncertainty_join_handoff(
            "join",
            prepare_uncertainty_join((source(0, selected_ref), source(1, supporting_ref))),
            timestamp=started_at,
        )
        dag.record_governance_decision(
            pass_id="profile-gate",
            decision="limited",
            evidence_refs=[selected_ref],
            timestamp=started_at,
        )

        graph = dag.finalize()
        node_activity_id = "activity:node:run-uncertainty-join-cross-path:producer"
        consumer_activity_id = "activity:node:run-uncertainty-join-cross-path:consumer"
        join_activity_id = "activity:uncertainty_join:run-uncertainty-join-cross-path:join"
        governance_activity_id = "activity:governance:run-uncertainty-join-cross-path:profile-gate"
        produced_entities = {
            edge.source_id
            for edge in graph.edges
            if edge.target_id == node_activity_id and edge.relation.value == "wasGeneratedBy"
        }
        joined_entities = {
            edge.target_id
            for edge in graph.edges
            if edge.source_id == join_activity_id and edge.relation.value == "used"
        }
        governed_entities = {
            edge.target_id
            for edge in graph.edges
            if edge.source_id == governance_activity_id and edge.relation.value == "used"
        }
        read_entities = {
            edge.target_id
            for edge in graph.edges
            if edge.source_id == consumer_activity_id and edge.relation.value == "used"
        }

        assert len(produced_entities) == 1
        selected_entity_id = next(iter(produced_entities))
        assert selected_entity_id in read_entities
        assert selected_entity_id in joined_entities
        assert selected_entity_id in governed_entities
        assert graph.entities[selected_entity_id].attributes["manifest_profile_sha256"] == (
            selected_ref.manifest_profile_sha256
        )


class TestRecordLLMCall:
    def test_record_llm_call(self) -> None:
        dag = RunProvenanceDAG(run_id="run-003")
        dag.record_llm_call(
            node_alias="drafter",
            model_id="gpt-4o",
            temperature=0.7,
            seed=42,
            input_tokens=100,
            output_tokens=200,
        )

        graph = dag.finalize()

        # Model agent should be added
        model_agent_id = "agent:model:gpt-4o"
        assert model_agent_id in graph.agents
        assert graph.agents[model_agent_id].agent_type.value == "model"

        # An LLM call activity should exist
        llm_activities = [a for a in graph.activities.values() if a.activity_type.value == "query"]
        assert len(llm_activities) == 1
        assert "gpt-4o" in llm_activities[0].label

    def test_llm_record_retention_is_bounded(self) -> None:
        dag = RunProvenanceDAG(run_id="run-003b", max_llm_records=2)
        for idx in range(3):
            dag.record_llm_call(
                node_alias=f"drafter_{idx}",
                model_id="gpt-4o",
                temperature=0.1,
                input_tokens=10,
                output_tokens=20,
            )

        assert len(dag.llm_records) == 2
        assert dag.graph.metadata["llm_records_retention_limit"] == 2
        assert dag.graph.metadata["llm_records_dropped"] == 1


class TestToProvJson:
    def test_to_prov_json(self) -> None:
        dag = RunProvenanceDAG(run_id="run-004")
        t0 = datetime(2026, 1, 1, 12, 0, 0)
        t1 = datetime(2026, 1, 1, 12, 1, 0)

        dag.record_node_execution(
            alias="step1",
            node_id="n1",
            started_at=t0,
            ended_at=t1,
            input_refs=["in-1"],
            output_refs=["out-1"],
        )

        prov_json = dag.to_prov_json()

        # PROV-JSON must have required top-level keys
        assert "prefix" in prov_json
        assert "agent" in prov_json
        assert "activity" in prov_json
        assert "entity" in prov_json
