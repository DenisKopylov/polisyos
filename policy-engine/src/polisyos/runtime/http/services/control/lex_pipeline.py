"""Lex pipeline control-plane endpoint behavior."""

from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from polisyos.common.logger import get_logger
from polisyos.core.contracts.control import (
    LexGraphStatsResponse,
    LexPipelineStatusResponse,
    LexSearchRequest,
    LexSourceRelationRefusal,
    LexTriggerRequest,
    LexTriggerResponse,
)
from polisyos.data_forge.read_api.legal import (
    LEGAL_SOURCE_RELATION_REFUSAL,
    LegalSourceRelationRefusal,
    LegalSourceRelationVerificationMissingError,
)
from polisyos.runtime.http.execution_policy import RuntimePrincipal

from .._control_contracts import _build_api_meta
from .lex_search_profile import (
    LexSearchProfileAvailableResponse,
    LexSearchProfileRefusedResponse,
    LexSearchProfileResponse,
    selected_legal_fact_query_intent,
)
from .lex_search_projection import LexSearchResponse, LexSearchResultItem

if TYPE_CHECKING:
    from collections.abc import Mapping

    from polisyos.core.contracts.control import ExecutionProfile, PolicyFlags
    from polisyos.lex.knowledge import LegalQueryProfile
    from polisyos.runtime.http.container import LegalQueryEncoderProvider
    from polisyos.runtime.http.execution_policy import (
        ResolvedExecutionPolicy,
    )
    from polisyos.runtime.http.services.run_operation_idempotency import (
        RuntimeOperationIntentRecord,
    )

    from ..control_plane_store import (
        ControlJobExecutionScope,
        ControlJobRecord,
        ControlPlaneStore,
    )


class _LexPipelineHost(Protocol):
    """Structural host contract supplied by the composed control-plane service."""

    _control_store: ControlPlaneStore

    def _load_payload_ref(self, payload_ref: str, *, kind: str) -> dict[str, Any]: ...

    def _resolve_execution_policy(
        self,
        *,
        requested_profile: ExecutionProfile | None,
        policy_flags: PolicyFlags,
        principal: RuntimePrincipal | None,
    ) -> ResolvedExecutionPolicy: ...

    def _enqueue_job(
        self,
        *,
        job_id: str,
        job_kind: str,
        run_id: str | None,
        pipeline_id: str | None,
        payload: dict[str, Any],
        policy: ResolvedExecutionPolicy,
        request_id: str | None = None,
    ) -> ControlJobRecord: ...

    def _collect_lex_progress(
        self,
        *,
        output_dir: Path | None,
        state: str,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def _emit_runtime_diagnostic_event(
        self,
        *,
        job_id: str,
        run_id: str | None,
        execution_profile: str,
        phase: str,
        event_type: str,
        state_before: str | None = None,
        state_after: str | None = None,
        payload: Mapping[str, Any] | None = None,
        event_payload: Mapping[str, Any] | None = None,
        artifact_refs: list[str] | tuple[str, ...] | None = None,
        execution_scope: ControlJobExecutionScope,
    ) -> object: ...


logger = get_logger(__name__)


def _legal_relation_refusal_projection(
    refusal: LegalSourceRelationRefusal = LEGAL_SOURCE_RELATION_REFUSAL,
) -> LexSourceRelationRefusal:
    """Project the shared Data Forge refusal into the canonical HTTP DTO."""
    return LexSourceRelationRefusal(**refusal.to_payload())


def _legal_query_profiles_from_request(
    request: LexSearchRequest,
) -> tuple[LegalQueryProfile, ...]:
    """Convert exact request snapshots to immutable Legal owner profiles."""
    from polisyos.lex.knowledge import LegalQueryProfile, LegalQueryProfileError

    intent = request.query_generation_intent
    if intent is None:
        raise LegalQueryProfileError("query_profile_unavailable")
    if not intent:
        raise LegalQueryProfileError("query_profile_malformed")

    profiles: list[LegalQueryProfile] = []
    for item in intent:
        try:
            inventory = json.loads(item.inventory_json)
            canonical_inventory = json.dumps(
                inventory,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise LegalQueryProfileError("query_profile_malformed") from exc
        if (
            not isinstance(inventory, dict)
            or canonical_inventory != item.inventory_json
            or not isinstance(inventory.get("basis"), dict)
            or inventory["basis"].get("basis_kind") != item.basis_kind
        ):
            raise LegalQueryProfileError("query_profile_malformed")
        profiles.append(
            LegalQueryProfile(
                basis_kind=item.basis_kind,
                generation_id=item.generation_id,
                inventory_bytes=canonical_inventory.encode("utf-8"),
            )
        )
    return tuple(profiles)


class LexPipelineMixin:
    """Lex batch-pipeline endpoints for the control-plane service."""

    def bind_legal_query_encoder_provider(
        self,
        provider: LegalQueryEncoderProvider | None,
    ) -> None:
        """Bind the runtime-composed Legal encoder owner, if one is configured."""
        from polisyos.runtime.http.container import LegalQueryEncoderProvider

        if provider is not None and type(provider) is not LegalQueryEncoderProvider:
            raise TypeError("legal_query_encoder_provider_invalid")
        self._legal_query_encoder_provider = provider

    def trigger_lex_pipeline(
        self: _LexPipelineHost,
        request: LexTriggerRequest,
        *,
        request_id: str | None = None,
        principal: RuntimePrincipal | None = None,
        idempotency_key: str | None = None,
        actor_principal_type: str | None = None,
    ) -> LexTriggerResponse:
        """Queue or replay one scope-bound Lex operation intent."""
        from polisyos.core.canon import to_canonical_bytes
        from polisyos.runtime.http.errors import conflict, forbidden, unprocessable_entity
        from polisyos.runtime.http.services.run_operation_idempotency import (
            RuntimeOperationIntentKey,
        )

        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or len(idempotency_key) > 128
            or any(ord(character) < 33 or ord(character) > 126 for character in idempotency_key)
        ):
            raise unprocessable_entity(
                "One printable ASCII Idempotency-Key of at most 128 characters is required.",
                code="lex_trigger_intent_key_required_or_invalid",
            )
        if (
            not isinstance(principal, RuntimePrincipal)
            or not principal.authenticated
            or not principal.tenant_id
            or not principal.cell_id
            or not principal.subject
            or actor_principal_type not in {"user", "service"}
            or (actor_principal_type == "user" and not principal.actor_issuer_sha256)
        ):
            raise forbidden(
                "A verified tenant, cell, principal, and issuer are required for Lex intent.",
                code="lex_trigger_intent_scope_unavailable",
            )

        key_digest = hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()
        actor_binding = "|".join(
            (
                actor_principal_type,
                principal.subject,
                principal.actor_issuer_sha256 or "",
            )
        )
        actor_subject_sha256 = hashlib.sha256(actor_binding.encode("utf-8")).hexdigest()
        request_digest = hashlib.sha256(
            to_canonical_bytes(request.model_dump(mode="json"))
        ).hexdigest()
        intent_scope_digest = hashlib.sha256(
            to_canonical_bytes(
                {
                    "purpose": "runtime.lex_trigger.v1",
                    "tenant_id": principal.tenant_id,
                    "cell_id": principal.cell_id,
                    "actor_subject_sha256": actor_subject_sha256,
                    "idempotency_key_sha256": key_digest,
                }
            )
        ).hexdigest()
        run_id = f"lex-intent-{intent_scope_digest[:32]}"
        pipeline_id = f"lex_{intent_scope_digest[:32]}"
        job_id = f"lex-{intent_scope_digest[:32]}"
        intent_key = RuntimeOperationIntentKey(
            purpose="runtime.lex_trigger.v1",
            tenant_id=principal.tenant_id,
            cell_id=principal.cell_id,
            actor_subject_sha256=actor_subject_sha256,
            run_id=run_id,
            intent_id=key_digest,
            body_sha256=request_digest,
            scope_kind="route",
            scope_id="control.lex.trigger",
        )
        intent_scope_digest = hashlib.sha256(
            to_canonical_bytes(list(intent_key.scope_identity))
        ).hexdigest()
        binding = {
            "schema_version": "polisyos.runtime.lex_trigger_intent_binding.v1",
            "scope_identity_sha256": intent_scope_digest,
            "body_sha256": request_digest,
            "idempotency_key_sha256": key_digest,
            "principal_type": actor_principal_type,
            "actor_issuer_sha256": principal.actor_issuer_sha256,
        }
        stages: set[str] = set()
        sc = request.stages
        if sc.parse:
            stages.add("parse")
        if sc.structure:
            stages.add("structure")
        if sc.spo:
            stages.add("spo")
        if sc.graph:
            stages.add("graph")
        if sc.embed:
            stages.add("embed")
        policy = self._resolve_execution_policy(
            requested_profile=request.execution_profile,
            policy_flags=request.policy_flags,
            principal=principal,
        )

        def operation_event_payload(result: LexTriggerResponse) -> dict[str, Any]:
            result_json = result.model_dump_json()
            return {
                "schema_version": "polisyos.runtime.lex_trigger_result.v1",
                "scope_identity_sha256": intent_scope_digest,
                "body_sha256": request_digest,
                "pipeline_id": result.pipeline_id,
                "job_id": result.job_id,
                "status": result.status,
                "effective_execution_profile": result.effective_execution_profile,
                "result_sha256": hashlib.sha256(result_json.encode("utf-8")).hexdigest(),
            }

        def complete(result: LexTriggerResponse, *, owner_token: str) -> None:
            self._control_store.complete_runtime_operation_intent_with_outbox(
                key=intent_key,
                owner_token=owner_token,
                result_ref_json=result.model_dump_json(),
                topic="runtime.lex_trigger.completed.v1",
                event_key="runtime.lex_trigger:" + intent_scope_digest,
                payload=operation_event_payload(result),
            )

        def refresh_meta(result: LexTriggerResponse) -> LexTriggerResponse:
            return result.model_copy(update={"meta": _build_api_meta(request_id)})

        def read_completed_result(record: RuntimeOperationIntentRecord) -> LexTriggerResponse:
            if not record.result_ref_json or not record.event_id or record.run_id != run_id:
                raise conflict(
                    "The prior Lex operation result cannot be verified.",
                    code="lex_trigger_intent_unresolved",
                )
            try:
                prior = LexTriggerResponse.model_validate_json(record.result_ref_json, strict=True)
                event = self._control_store.get_outbox_event(record.event_id)
            except (TypeError, ValueError, RuntimeError) as exc:
                raise conflict(
                    "The prior Lex operation result cannot be verified.",
                    code="lex_trigger_intent_unresolved",
                ) from exc
            if (
                prior.pipeline_id != pipeline_id
                or prior.job_id != job_id
                or event is None
                or event.topic != "runtime.lex_trigger.completed.v1"
                or event.event_key != "runtime.lex_trigger:" + intent_scope_digest
                or event.run_id != run_id
                or event.job_id is not None
                or to_canonical_bytes(event.payload)
                != to_canonical_bytes(operation_event_payload(prior))
            ):
                raise conflict(
                    "The prior Lex operation result cannot be verified.",
                    code="lex_trigger_intent_unresolved",
                )
            return refresh_meta(prior)

        def recover_created_job() -> LexTriggerResponse | None:
            job = self._control_store.get_job(job_id)
            if job is None:
                return None
            try:
                scope, _manifest_ref = self._control_store._reconcile_control_job_creation_envelope(
                    job,
                    expected_actor_issuer_sha256=principal.actor_issuer_sha256,
                )
                stored_payload = self._load_payload_ref(
                    job.payload_ref,
                    kind="runtime.control_job_payload.lex_pipeline",
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise conflict(
                    "The queued Lex operation cannot be reconciled safely.",
                    code="lex_trigger_intent_unresolved",
                ) from exc
            expected_inputs = {
                "pipeline_id": pipeline_id,
                "cards_path": request.cards_path,
                "texts_path": request.texts_path,
                "output_dir": str(Path(request.output_dir)),
                "stages": sorted(stages),
                "status_filter": list(request.status_filter or []),
                "llm_model": request.llm_model,
                "resume": request.resume,
                "lex_trigger_intent_binding": binding,
            }
            if (
                job.kind != "lex_pipeline"
                or job.job_id != job_id
                or job.pipeline_id != pipeline_id
                or job.run_id is not None
                or job.submitted_by != principal.subject
                or scope.status != "established"
                or scope.tenant_id != principal.tenant_id
                or scope.cell_id != principal.cell_id
                or scope.actor_subject != principal.subject
                or any(
                    stored_payload.get(field) != value for field, value in expected_inputs.items()
                )
            ):
                raise conflict(
                    "The queued Lex operation does not match this authenticated intent.",
                    code="lex_trigger_intent_unresolved",
                )
            return LexTriggerResponse(
                meta=_build_api_meta(request_id),
                status="accepted",
                pipeline_id=pipeline_id,
                job_id=job_id,
                effective_execution_profile=job.effective_execution_profile,
                message=f"Pipeline {pipeline_id} launched with stages: {', '.join(sorted(stages))}",
            )

        claim = self._control_store.begin_runtime_operation_intent(intent_key)
        if claim.disposition == "body_conflict":
            raise conflict(
                "Idempotency-Key already belongs to a different Lex request.",
                code="lex_trigger_intent_body_conflict",
            )
        if claim.disposition == "completed":
            if claim.record is None:
                raise conflict(
                    "The prior Lex operation result cannot be verified.",
                    code="lex_trigger_intent_unresolved",
                )
            return read_completed_result(claim.record)
        if claim.disposition != "owner" or claim.owner_token is None:
            recovered = recover_created_job()
            if recovered is not None:
                return recovered
            raise conflict(
                "The prior Lex operation remains unresolved and was not dispatched again.",
                code="lex_trigger_intent_unresolved",
            )

        owner_token = claim.owner_token
        if not stages:
            rejected = LexTriggerResponse(
                meta=_build_api_meta(request_id),
                status="rejected",
                pipeline_id=pipeline_id,
                job_id=job_id,
                effective_execution_profile=policy.effective_profile,
                message="No stages selected.",
            )
            complete(rejected, owner_token=owner_token)
            return rejected

        output_dir = Path(request.output_dir)
        result = LexTriggerResponse(
            meta=_build_api_meta(request_id),
            status="accepted",
            pipeline_id=pipeline_id,
            job_id=job_id,
            effective_execution_profile=policy.effective_profile,
            message=f"Pipeline {pipeline_id} launched with stages: {', '.join(sorted(stages))}",
        )
        job_payload = {
            "pipeline_id": pipeline_id,
            "cards_path": request.cards_path,
            "texts_path": request.texts_path,
            "output_dir": str(output_dir),
            "stages": sorted(stages),
            "status_filter": list(request.status_filter or []),
            "llm_model": request.llm_model,
            "resume": request.resume,
            "lex_trigger_intent_binding": binding,
        }
        try:
            self._enqueue_job(
                job_id=job_id,
                job_kind="lex_pipeline",
                run_id=None,
                pipeline_id=pipeline_id,
                payload=job_payload,
                policy=policy,
                request_id=request_id,
            )
        except Exception:
            recovered = recover_created_job()
            if recovered is not None:
                with contextlib.suppress(OSError, RuntimeError, TypeError, ValueError):
                    complete(recovered, owner_token=owner_token)
                return recovered
            raise
        try:
            complete(result, owner_token=owner_token)
        except (OSError, RuntimeError, TypeError, ValueError):
            recovered = recover_created_job()
            if recovered is None:
                raise
            with contextlib.suppress(OSError, RuntimeError, TypeError, ValueError):
                complete(recovered, owner_token=owner_token)
            return recovered
        return result

    def _run_lex_pipeline_job(
        self: _LexPipelineHost,
        *,
        job: ControlJobRecord,
        payload: dict[str, Any],
        capability_manifest_ref: str,
        execution_scope: ControlJobExecutionScope,
    ) -> None:
        import asyncio

        from polisyos.data_forge.read_api.legal import BatchConfig, run_batch_pipeline

        output_dir = Path(str(payload["output_dir"]))
        progress = {
            "output_dir": str(output_dir),
            "state": "running",
            "stages": list(payload.get("stages") or []),
        }
        self._control_store.update_progress_state(
            job_id=job.job_id,
            state="running",
            progress=progress,
        )
        config = BatchConfig(
            cards_path=Path(str(payload["cards_path"])),
            texts_path=Path(str(payload["texts_path"])),
            output_dir=output_dir,
            llm_model=str(payload.get("llm_model") or ""),
            stages=frozenset(str(item) for item in (payload.get("stages") or [])),
            resume=bool(payload.get("resume")),
            status_filter=(
                frozenset(str(item) for item in (payload.get("status_filter") or []))
                if payload.get("status_filter")
                else None
            ),
        )
        try:
            asyncio.run(run_batch_pipeline(config))
        except Exception:
            raise
        final_progress = self._collect_lex_progress(
            output_dir=output_dir,
            state="completed",
            existing=progress,
        )
        self._control_store.complete_job(
            job_id=job.job_id,
            pipeline_id=job.pipeline_id,
            capability_manifest_ref=capability_manifest_ref,
            progress=final_progress,
        )
        self._emit_runtime_diagnostic_event(
            execution_scope=execution_scope,
            job_id=job.job_id,
            run_id=job.run_id,
            execution_profile=job.effective_execution_profile,
            phase="lex_pipeline",
            event_type="polisyos.runtime.diagnostic.phase_transition.v1",
            state_before="running",
            state_after="completed",
            payload=payload,
            event_payload={
                "job_kind": job.kind,
                "pipeline_id": job.pipeline_id,
                "progress_event_authority": "progress_reference_only",
            },
            artifact_refs=[capability_manifest_ref],
        )

    def get_lex_pipeline_status(
        self: _LexPipelineHost,
        pipeline_id: str,
        *,
        request_id: str | None = None,
    ) -> LexPipelineStatusResponse:
        """Return durable Lex pipeline state merged with file-backed progress summaries."""
        record = self._control_store.get_job_by_pipeline(pipeline_id)
        if record is None:
            return LexPipelineStatusResponse(
                meta=_build_api_meta(request_id),
                pipeline_id=pipeline_id,
                state="failed",
                error_message="Pipeline not found.",
            )

        info = dict(record.progress)
        output_dir_raw = str(info.get("output_dir") or "").strip()
        output_dir = Path(output_dir_raw) if output_dir_raw else None
        merged_progress = self._collect_lex_progress(
            output_dir=output_dir,
            state=record.state,
            existing=info,
        )
        if merged_progress != info:
            self._control_store.upsert_progress(job_id=record.job_id, progress=merged_progress)
            info = merged_progress
        progress_summary = dict(info.get("progress_summary") or {})

        return LexPipelineStatusResponse(
            meta=_build_api_meta(request_id),
            pipeline_id=pipeline_id,
            state=record.state,
            progress_summary=progress_summary,
            error_message=record.error_message,
        )

    def get_lex_search_profile(
        self,
        output_dir: str,
        *,
        request_id: str | None = None,
    ) -> LexSearchProfileResponse:
        """Return the selected fact-generation snapshot for a search request."""
        from polisyos.lex.knowledge import LegalQueryProfileError

        try:
            intent = selected_legal_fact_query_intent(output_dir)
        except LegalQueryProfileError as exc:
            return LexSearchProfileRefusedResponse(
                meta=_build_api_meta(request_id),
                status="refused",
                output_dir=output_dir,
                refusal_code=exc.code,
            )

        return LexSearchProfileAvailableResponse(
            meta=_build_api_meta(request_id),
            status="available",
            output_dir=output_dir,
            query_generation_intent=intent,
        )

    def get_lex_graph_stats(
        self,
        output_dir_str: str,
        *,
        request_id: str | None = None,
    ) -> LexGraphStatsResponse:
        """Inspect a Lex DuckDB graph database and return aggregate/top-k statistics."""
        import duckdb

        db_path = Path(output_dir_str) / "lex_knowledge_graph.duckdb"

        if not db_path.exists():
            return LexGraphStatsResponse(
                meta=_build_api_meta(request_id),
                db_exists=False,
            )

        try:
            con = duckdb.connect(str(db_path), read_only=True)
            entity_row = con.execute("SELECT COUNT(*) FROM lex_entities").fetchone()
            fact_row = con.execute("SELECT COUNT(*) FROM lex_facts").fetchone()
            provision_row = con.execute("SELECT COUNT(*) FROM lex_provisions").fetchone()
            if entity_row is None or fact_row is None or provision_row is None:
                raise RuntimeError("lex graph count query returned no rows")
            entities = entity_row[0]
            facts = fact_row[0]
            provisions = provision_row[0]

            top_preds = [
                {"predicate": r[0], "count": r[1]}
                for r in con.execute(
                    "SELECT predicate, COUNT(*) AS cnt FROM lex_facts "
                    "GROUP BY predicate ORDER BY cnt DESC LIMIT 10"
                ).fetchall()
            ]

            top_types = [
                {"entity_type": r[0], "count": r[1]}
                for r in con.execute(
                    "SELECT entity_type, COUNT(*) AS cnt FROM lex_entities "
                    "GROUP BY entity_type ORDER BY cnt DESC LIMIT 10"
                ).fetchall()
            ]

            con.close()

            return LexGraphStatsResponse(
                meta=_build_api_meta(request_id),
                total_entities=entities,
                total_facts=facts,
                total_provisions=provisions,
                top_predicates=top_preds,
                top_entity_types=top_types,
                db_exists=True,
            )
        except (duckdb.Error, OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.warning("Failed to read lex graph stats: %s", exc)
            return LexGraphStatsResponse(
                meta=_build_api_meta(request_id),
                db_exists=False,
            )

    def search_lex_graph(
        self,
        request: LexSearchRequest,
        *,
        request_id: str | None = None,
    ) -> LexSearchResponse:
        """Search Lex facts, preserving text fallback and typed vector refusal."""
        db_path = Path(request.output_dir) / "lex_knowledge_graph.duckdb"

        from polisyos.lex.knowledge import LegalQueryProfileError

        profile_error: LegalQueryProfileError | None = None
        try:
            query_profile = _legal_query_profiles_from_request(request)
        except LegalQueryProfileError as exc:
            query_profile = None
            profile_error = exc

        import duckdb

        try:
            try:
                db_path.stat()
            except (FileNotFoundError, NotADirectoryError):
                return LexSearchResponse(
                    meta=_build_api_meta(request_id),
                    query=request.query,
                    results=[],
                    total=None,
                    search_status="graph_missing",
                    search_mode=None,
                    vector_refusal_code=profile_error.code if profile_error is not None else None,
                    legal_relation_refusal=_legal_relation_refusal_projection(),
                )
            from polisyos.lex import LegalKnowledgeGraph

            query_encoder: object | None = None
            query_runtime_material_owner: object | None = None
            provider_error: LegalQueryProfileError | None = None
            provider = getattr(self, "_legal_query_encoder_provider", None)
            if profile_error is None and provider is not None:
                from polisyos.runtime.http.container import LegalQueryEncoderProvider

                if type(provider) is not LegalQueryEncoderProvider:
                    provider_error = LegalQueryProfileError("query_encoder_provider_invalid")
                else:
                    # Defer material resolution until the shared Legal reader
                    # has checked current intent and projected members.
                    query_encoder = provider.encoder
                    query_runtime_material_owner = provider.runtime_material_owner

            graph = LegalKnowledgeGraph(
                db_path=db_path,
                index_dir=Path(request.output_dir),
                query_encoder=query_encoder,
                query_profile=query_profile,
                query_encoder_refusal=provider_error,
                query_runtime_material_owner=query_runtime_material_owner,
            )
            try:
                if profile_error is None:
                    # Parsed intent always traverses fresh Legal admission so
                    # stale requests and member drift retain refusal precedence.
                    raw_results, query_status = graph.hybrid_search_with_status(
                        request.query,
                        top_k=request.top_k,
                        trust_tier="search_candidate",
                        include_candidates=True,
                    )
                    refusal_code = query_status.code if query_status is not None else None
                    search_mode = "vector" if refusal_code is None else "text"
                else:
                    raw_results = graph.text_search(
                        request.query,
                        top_k=request.top_k,
                        trust_tier="search_candidate",
                        include_candidates=True,
                    )
                    refusal_code = profile_error.code
                    search_mode = "text"
            finally:
                graph.close()

            results = [
                LexSearchResultItem.model_validate(result.model_dump()) for result in raw_results
            ]

            return LexSearchResponse(
                meta=_build_api_meta(request_id),
                query=request.query,
                results=results,
                total=len(results),
                search_status="executed",
                search_mode=search_mode,
                vector_refusal_code=refusal_code,
                legal_relation_refusal=_legal_relation_refusal_projection(),
            )
        except LegalSourceRelationVerificationMissingError as exc:
            return LexSearchResponse(
                meta=_build_api_meta(request_id),
                query=request.query,
                results=[],
                total=None,
                search_status="relation_verification_missing",
                search_mode=None,
                vector_refusal_code=profile_error.code if profile_error is not None else None,
                legal_relation_refusal=_legal_relation_refusal_projection(exc.refusal),
            )
        except (
            duckdb.Error,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            logger.warning("Lex graph search failed: %s", exc)
            return LexSearchResponse(
                meta=_build_api_meta(request_id),
                query=request.query,
                results=[],
                total=None,
                search_status="search_failed",
                search_mode=None,
                vector_refusal_code=profile_error.code if profile_error is not None else None,
                legal_relation_refusal=_legal_relation_refusal_projection(),
            )
