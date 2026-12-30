"""Tests for fallback router."""

from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from hashlib import sha256
from unittest.mock import AsyncMock, patch

import pytest

from polisyos.core.artifacts import ArtifactID
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.core.llm import LLMProducerOperationBinding, LLMSettlementOwnershipError
from polisyos.scientist.orchestration.llm.fallback_router import (
    AdaptiveRecipientController,
    EndpointConfig,
    FallbackDispatchOutcomeUnknown,
    FallbackDispatchUnrun,
    FallbackRouter,
    GatewayRouteUnavailable,
    LLMOperationRetryBudget,
    _current_recipient_controller,
    _recipient_endpoint_fingerprint,
)
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient


def _ok_response(content: str = "ok") -> dict[str, object]:
    return {"model": "fixture-model", "choices": [{"message": {"content": content}}]}


def _wire_response_for(kwargs: dict[str, object]) -> dict[str, object]:
    payload = kwargs.get("payload")
    model = payload.get("model") if isinstance(payload, dict) else "fixture-model"
    return {"model": model, "choices": [{"message": {"content": "ok"}}]}


def _operation_binding() -> LLMProducerOperationBinding:
    def _selected_ref(kind: str) -> SelectedArtifactRef:
        digest = sha256(kind.encode()).hexdigest()
        return SelectedArtifactRef(
            artifact_id=ArtifactID.from_sha256_hex(digest),
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{digest}",
        )

    return LLMProducerOperationBinding(
        operation_ref=_selected_ref("fixture.operation"),
        input_refs=(_selected_ref("fixture.input"),),
        input_sha256=f"sha256:{sha256(b'fixture-input').hexdigest()}",
        result_schema_ref=_selected_ref("fixture.result"),
        consumer_ref=_selected_ref("fixture.consumer"),
        permission_ref=_selected_ref("fixture.permission"),
        profile_id="fixture-bound-profile",
        profile_fingerprint=f"sha256:{'c' * 64}",
        endpoint_fingerprint=f"sha256:{'d' * 64}",
        operation_id="fixture-operation-1",
        spend_identity="fixture-spend-1",
    )


def _gateway_payload_digest(endpoint: EndpointConfig, *, user: str) -> str:
    client = GatewayLLMClient(
        base_url=endpoint.url,
        api_key=endpoint.api_key,
        model=endpoint.model,
        timeout_s=endpoint.timeout_s,
        provider_hint=endpoint.provider_hint,
        preset=endpoint.preset,
        default_plugins=[dict(plugin) for plugin in endpoint.default_plugins],
    )
    prepared = client.prepare_cache_request(user=user)
    assert prepared.wire_payload is not None
    return sha256(prepared.wire_payload).hexdigest()


class _HTTPFailure(RuntimeError):
    def __init__(self, status: int, *, retry_after_s: float | None = None) -> None:
        super().__init__(f"fixture HTTP status {status}")
        self.status = status
        self.retry_after_s = retry_after_s


@pytest.fixture
def two_endpoints():
    return [
        EndpointConfig(url="http://primary.test", api_key="k1", model="m1", priority=0),
        EndpointConfig(url="http://secondary.test", api_key="k2", model="m2", priority=1),
    ]


class TestFallbackRouter:
    def test_empty_endpoints_raises(self):
        with pytest.raises(ValueError, match="At least one endpoint"):
            FallbackRouter([])

    @pytest.mark.asyncio
    async def test_primary_success(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            new_callable=AsyncMock,
            return_value=_ok_response("primary"),
        ):
            result = await router.generate(user="hi")
            assert result.content == "primary"

    @pytest.mark.asyncio
    async def test_failover_to_secondary(self, two_endpoints):
        call_count = 0

        async def _mock_generate(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("primary down")
            return _ok_response("secondary")

        router = FallbackRouter(two_endpoints)
        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_mock_generate,
        ):
            result = await router.generate(user="hi")
            assert result.content == "secondary"

    @pytest.mark.asyncio
    async def test_all_endpoints_down(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        with (
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                new_callable=AsyncMock,
                side_effect=RuntimeError("down"),
            ),
            pytest.raises(RuntimeError, match="All LLM endpoints exhausted"),
        ):
            await router.generate(user="hi")

    @pytest.mark.asyncio
    async def test_failover_emits_degraded_path(self, two_endpoints):
        call_count = 0

        async def _mock_generate(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("primary down")
            return _ok_response("secondary")

        router = FallbackRouter(two_endpoints)
        with (
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                side_effect=_mock_generate,
            ),
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.emit_degraded_path",
            ) as degraded,
        ):
            result = await router.generate(user="hi")

        assert result.content == "secondary"
        degraded.assert_called_once()

    @pytest.mark.asyncio
    async def test_keyboard_interrupt_is_not_swallowed(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        with (
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                new_callable=AsyncMock,
                side_effect=KeyboardInterrupt("stop"),
            ),
            pytest.raises(KeyboardInterrupt, match="stop"),
        ):
            await router.generate(user="hi")

    def test_endpoint_health_reporting(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        health = router.endpoint_health()
        assert len(health) == 2
        assert all(h["health"] == "healthy" for h in health)

    def test_default_recipient_controllers_are_isolated_by_running_loop(self):
        first_loop = asyncio.new_event_loop()
        second_loop = asyncio.new_event_loop()

        async def _get_controller():
            return _current_recipient_controller()

        try:
            first = first_loop.run_until_complete(_get_controller())
            assert first_loop.run_until_complete(_get_controller()) is first
            second = second_loop.run_until_complete(_get_controller())
            assert second is not first
        finally:
            first_loop.close()
            second_loop.close()

    @pytest.mark.asyncio
    async def test_exact_operation_uses_shared_loop_controller_and_binding_endpoint(self):
        endpoint = EndpointConfig(
            url="http://primary.test",
            model="fixture-model",
        )
        payload_digest = _gateway_payload_digest(endpoint, user="bound operation")
        binding = _operation_binding().model_copy(
            update={"input_sha256": f"sha256:{payload_digest}"}
        )
        router = FallbackRouter(
            [endpoint],
            operation_binding=binding,
            dispatch_admission=lambda dispatch: nullcontext(),
        )
        with pytest.raises(
            LLMSettlementOwnershipError,
            match="llm_recipient_profile_binding_mismatch",
        ):
            FallbackRouter(
                [endpoint],
                operation_binding=binding,
                dispatch_admission=lambda dispatch: nullcontext(),
                profile_id="different-profile",
            )
        controller = _current_recipient_controller()

        async def _post_after_fence(**kwargs):
            fence = kwargs.get("_before_dispatch")
            assert fence is not None
            with fence():
                pass
            return _wire_response_for(kwargs)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_post_after_fence,
        ):
            await router.generate(user="bound operation")
            await router.generate(user="bound operation")

        assert _current_recipient_controller() is controller
        assert (binding.profile_id, binding.endpoint_fingerprint) in controller._states
        assert (
            binding.profile_id,
            _recipient_endpoint_fingerprint(endpoint, endpoint.model),
        ) not in controller._states
        assert controller.snapshot(
            profile_id=binding.profile_id,
            endpoint_fingerprint=binding.endpoint_fingerprint,
        ) == {"limit": 1, "active": 0, "queued": 0}

    @pytest.mark.asyncio
    async def test_exact_operation_rejects_changed_body_before_new_admission(self):
        endpoint = EndpointConfig(url="http://primary.test", model="fixture-model")
        payload_digest = _gateway_payload_digest(endpoint, user="first body")
        binding = _operation_binding().model_copy(
            update={"input_sha256": f"sha256:{payload_digest}"}
        )
        admitted: list[object] = []

        def _admit(dispatch):
            admitted.append(dispatch)
            return nullcontext()

        router = FallbackRouter(
            [endpoint],
            operation_binding=binding,
            dispatch_admission=_admit,
        )

        async def _post_after_fence(**kwargs):
            fence = kwargs.get("_before_dispatch")
            assert fence is not None
            with fence():
                pass
            return _wire_response_for(kwargs)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_post_after_fence,
        ):
            await router.generate(user="first body")
            assert len(admitted) == 1
            with pytest.raises(
                LLMSettlementOwnershipError,
                match="gateway_operation_payload_binding_mismatch",
            ):
                await router.generate(user="changed tool-loop body")

        assert len(admitted) == 1

    @pytest.mark.asyncio
    async def test_circuit_breaker_recovery(self, two_endpoints):
        """After failure_threshold failures, endpoint becomes unhealthy
        then recovers after recovery_timeout_s."""
        router = FallbackRouter(
            two_endpoints,
            failure_threshold=2,
            recovery_timeout_s=0.05,  # very short for test
        )
        # Simulate failures on primary
        for state in router._states:
            if state.config.url == "http://primary.test":
                state.record_failure()
                state.record_failure()
                break

        health = router.endpoint_health()
        primary_health = next(h for h in health if h["url"] == "http://primary.test")
        assert primary_health["health"] == "unhealthy"

        # Wait for recovery
        await asyncio.sleep(0.1)

        # Health reporting is read-only; recovery transition happens in routing.
        health = router.endpoint_health()
        primary_health = next(h for h in health if h["url"] == "http://primary.test")
        assert primary_health["health"] == "unhealthy"

        # Should now be available (degraded)
        available = router._available_endpoints()
        urls = {s.config.url for s in available}
        assert "http://primary.test" in urls
        health = router.endpoint_health()
        primary_health = next(h for h in health if h["url"] == "http://primary.test")
        assert primary_health["health"] == "degraded"

    @pytest.mark.asyncio
    async def test_adaptive_limit_changes_are_per_profile_and_endpoint(self):
        controller = AdaptiveRecipientController(
            min_concurrency=1,
            max_concurrency=4,
            max_queue=2,
            success_window=1,
            stabilization_s=0,
        )
        primary = EndpointConfig(
            url="http://primary.test",
            model="fixture-model",
            provider_hint="fixture",
        )
        secondary = EndpointConfig(
            url="http://secondary.test",
            model="fixture-model",
            provider_hint="fixture",
        )
        primary_fingerprint = _recipient_endpoint_fingerprint(primary, primary.model)
        secondary_fingerprint = _recipient_endpoint_fingerprint(secondary, secondary.model)
        primary_router = FallbackRouter(
            [primary],
            profile_id="fixture-profile",
            recipient_controller=controller,
        )
        secondary_router = FallbackRouter(
            [secondary],
            profile_id="fixture-profile",
            recipient_controller=controller,
        )

        async def _success(**kwargs):
            return _ok_response()

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_success,
        ):
            for _ in range(3):
                await primary_router.generate(user="hi")

            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=primary_fingerprint,
            ) == {"limit": 4, "active": 0, "queued": 0}
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=secondary_fingerprint,
            ) == {"limit": 1, "active": 0, "queued": 0}

            async def _rate_limited(**kwargs):
                raise _HTTPFailure(429, retry_after_s=30)

            with (
                patch(
                    "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                    side_effect=_rate_limited,
                ),
                pytest.raises(RuntimeError, match="All LLM endpoints exhausted"),
            ):
                await primary_router.generate(user="hi")

            await secondary_router.generate(user="hi")

        assert controller.snapshot(
            profile_id="fixture-profile",
            endpoint_fingerprint=primary_fingerprint,
        ) == {"limit": 2, "active": 0, "queued": 0}
        assert controller.snapshot(
            profile_id="fixture-profile",
            endpoint_fingerprint=secondary_fingerprint,
        ) == {"limit": 2, "active": 0, "queued": 0}

        with pytest.raises(FallbackDispatchUnrun) as blocked:
            await primary_router.generate(user="hi")
        assert blocked.value.status == "unrun"
        assert blocked.value.reason == "no_available_recipient"

    @pytest.mark.asyncio
    async def test_retry_after_cooldown_is_opt_in_for_unmanaged_router(self):
        endpoint = EndpointConfig(
            url="http://primary.test",
            model="fixture-model",
        )
        router = FallbackRouter([endpoint])

        async def _rate_limited(**kwargs):
            raise _HTTPFailure(429, retry_after_s=60)

        with (
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                side_effect=_rate_limited,
            ),
            pytest.raises(RuntimeError, match="All LLM endpoints exhausted"),
        ):
            await router.generate(user="first")

        assert len(router._available_endpoints()) == 1

    @pytest.mark.asyncio
    async def test_bounded_queue_refuses_before_post_and_cancellation_releases_waiter(self):
        endpoint = EndpointConfig(
            url="http://primary.test",
            model="fixture-model",
            provider_hint="fixture",
        )
        controller = AdaptiveRecipientController(
            min_concurrency=1,
            max_concurrency=2,
            max_queue=1,
            queue_timeout_s=1,
            success_window=2,
            stabilization_s=0,
        )
        router = FallbackRouter(
            [endpoint],
            profile_id="fixture-profile",
            recipient_controller=controller,
        )
        fingerprint = _recipient_endpoint_fingerprint(endpoint, endpoint.model)
        post_started = asyncio.Event()
        release_post = asyncio.Event()
        post_count = 0

        async def _blocked_post(**kwargs):
            nonlocal post_count
            post_count += 1
            post_started.set()
            await release_post.wait()
            return _ok_response()

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_blocked_post,
        ):
            first = asyncio.create_task(router.generate(user="first"))
            await post_started.wait()
            second = asyncio.create_task(router.generate(user="second"))
            for _ in range(10):
                if (
                    controller.snapshot(
                        profile_id="fixture-profile",
                        endpoint_fingerprint=fingerprint,
                    )["queued"]
                    == 1
                ):
                    break
                await asyncio.sleep(0)

            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 1, "active": 1, "queued": 1}
            with pytest.raises(FallbackDispatchUnrun) as full:
                await router.generate(user="third")
            assert full.value.reason == "recipient_queue_full"
            assert post_count == 1

            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 1, "active": 1, "queued": 0}

            release_post.set()
            await first
            assert (
                controller.snapshot(
                    profile_id="fixture-profile",
                    endpoint_fingerprint=fingerprint,
                )["limit"]
                == 1
            )
            await router.generate(user="fourth")

        assert post_count == 2

    @pytest.mark.asyncio
    async def test_adaptive_growth_never_exceeds_maximum_simultaneous_posts(self):
        endpoint = EndpointConfig(url="http://primary.test", model="fixture-model")
        controller = AdaptiveRecipientController(
            min_concurrency=1,
            max_concurrency=2,
            max_queue=2,
            queue_timeout_s=1,
            success_window=1,
            stabilization_s=0,
        )
        router = FallbackRouter(
            [endpoint],
            profile_id="fixture-profile",
            recipient_controller=controller,
        )
        fingerprint = _recipient_endpoint_fingerprint(endpoint, endpoint.model)
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        two_posts_active = asyncio.Event()
        release_remaining = asyncio.Event()
        active_posts = 0
        max_active_posts = 0
        post_count = 0

        async def _barrier_post(**kwargs):
            nonlocal active_posts, max_active_posts, post_count
            post_count += 1
            current_post = post_count
            active_posts += 1
            max_active_posts = max(max_active_posts, active_posts)
            if current_post == 1:
                first_started.set()
                await release_first.wait()
            else:
                if active_posts == 2:
                    two_posts_active.set()
                await release_remaining.wait()
            active_posts -= 1
            return _ok_response()

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_barrier_post,
        ):
            tasks = [asyncio.create_task(router.generate(user=str(index))) for index in range(3)]
            await first_started.wait()
            for _ in range(10):
                if (
                    controller.snapshot(
                        profile_id="fixture-profile",
                        endpoint_fingerprint=fingerprint,
                    )["queued"]
                    == 2
                ):
                    break
                await asyncio.sleep(0)
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 1, "active": 1, "queued": 2}

            release_first.set()
            await two_posts_active.wait()
            assert max_active_posts == 2
            release_remaining.set()
            await asyncio.gather(*tasks)

        assert max_active_posts <= controller.max_concurrency
        assert controller.snapshot(
            profile_id="fixture-profile",
            endpoint_fingerprint=fingerprint,
        ) == {"limit": 2, "active": 0, "queued": 0}

    @pytest.mark.asyncio
    async def test_cold_and_warm_adaptive_capacity_respects_provider_ceiling_and_429(self):
        endpoint = EndpointConfig(url="http://primary.test", model="fixture-model")
        controller = AdaptiveRecipientController(
            min_concurrency=1,
            max_concurrency=3,
            max_queue=8,
            queue_timeout_s=1,
            success_window=2,
            stabilization_s=0,
        )
        router = FallbackRouter(
            [endpoint],
            profile_id="fixture-profile",
            recipient_controller=controller,
        )
        fingerprint = _recipient_endpoint_fingerprint(endpoint, endpoint.model)
        mode = "cold"
        active = 0
        peaks = {"cold": 0, "warm": 0, "after_429": 0}
        warm_ceiling_reached = asyncio.Event()
        post_429_slot_reached = asyncio.Event()
        release_warm_burst = asyncio.Event()
        release_post_429 = asyncio.Event()

        async def _measured_post(**kwargs):
            nonlocal active
            active += 1
            peaks[mode] = max(peaks.get(mode, 0), active)
            if mode == "warm" and active == 3:
                warm_ceiling_reached.set()
            if mode == "after_429" and active == 1:
                post_429_slot_reached.set()
            try:
                if mode == "warm":
                    await release_warm_burst.wait()
                elif mode == "after_429":
                    await release_post_429.wait()
                return _ok_response()
            finally:
                active -= 1

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_measured_post,
        ):
            await router.generate(user="cold-start")
            assert peaks["cold"] == 1
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 1, "active": 0, "queued": 0}

            mode = "warming"
            for index in range(3):
                await router.generate(user=f"warmup-{index}")
            assert (
                controller.snapshot(
                    profile_id="fixture-profile",
                    endpoint_fingerprint=fingerprint,
                )["limit"]
                == 3
            )

            mode = "warm"
            warm_tasks = [
                asyncio.create_task(router.generate(user=f"warm-burst-{index}"))
                for index in range(6)
            ]
            await asyncio.wait_for(warm_ceiling_reached.wait(), timeout=1)
            for _ in range(20):
                if (
                    controller.snapshot(
                        profile_id="fixture-profile",
                        endpoint_fingerprint=fingerprint,
                    )["queued"]
                    == 3
                ):
                    break
                await asyncio.sleep(0)
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 3, "active": 3, "queued": 3}
            assert peaks["warm"] == 3
            release_warm_burst.set()
            await asyncio.gather(*warm_tasks)

            async def _rate_limited(**kwargs):
                raise _HTTPFailure(429, retry_after_s=0)

            mode = "throttled"
            with (
                patch(
                    "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                    side_effect=_rate_limited,
                ),
                pytest.raises(RuntimeError, match="All LLM endpoints exhausted"),
            ):
                await router.generate(user="rate-limited")
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 1, "active": 0, "queued": 0}

            mode = "after_429"
            post_429_tasks = [
                asyncio.create_task(router.generate(user=f"post-429-{index}")) for index in range(3)
            ]
            await asyncio.wait_for(post_429_slot_reached.wait(), timeout=1)
            for _ in range(20):
                if (
                    controller.snapshot(
                        profile_id="fixture-profile",
                        endpoint_fingerprint=fingerprint,
                    )["queued"]
                    == 2
                ):
                    break
                await asyncio.sleep(0)
            assert controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=fingerprint,
            ) == {"limit": 1, "active": 1, "queued": 2}
            assert peaks["after_429"] == 1
            release_post_429.set()
            await asyncio.gather(*post_429_tasks)

    @pytest.mark.asyncio
    async def test_operation_budget_spans_fallback_and_refuses_extra_post(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        budget = LLMOperationRetryBudget(
            max_physical_attempts=1,
            timeout_s=1,
            retry_base_s=0,
            jitter_fraction=0,
        )
        post_count = 0

        async def _fail_after_admission(**kwargs):
            nonlocal post_count
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            before_dispatch()
            post_count += 1
            raise _HTTPFailure(502)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_fail_after_admission,
        ):
            with budget.scope(), pytest.raises(FallbackDispatchUnrun) as refused:
                await router.generate(user="hi")

        assert refused.value.status == "unrun"
        assert refused.value.reason == "physical_attempt_limit"
        assert budget.attempts_used == 1
        assert post_count == 1

    @pytest.mark.asyncio
    async def test_route_denial_rolls_back_provisional_operation_attempt(self, two_endpoints):
        admitted_urls: list[str] = []

        def _admit(dispatch):
            if dispatch.url == "http://primary.test":
                raise GatewayRouteUnavailable("fixture_route_denied")
            admitted_urls.append(dispatch.url)

        router = FallbackRouter(two_endpoints, dispatch_admission=_admit)
        budget = LLMOperationRetryBudget(
            max_physical_attempts=1,
            timeout_s=1,
            retry_base_s=0,
            jitter_fraction=0,
        )
        post_count = 0

        async def _post_after_admission(**kwargs):
            nonlocal post_count
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            before_dispatch()
            post_count += 1
            return _wire_response_for(kwargs)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_post_after_admission,
        ):
            with budget.scope():
                reply = await router.generate(user="hi")

        assert reply.content == "ok"
        assert admitted_urls == ["http://secondary.test"]
        assert budget.attempts_used == 1
        assert post_count == 1

    @pytest.mark.asyncio
    async def test_retry_after_delays_only_the_next_budgeted_route(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        budget = LLMOperationRetryBudget(
            max_physical_attempts=2,
            timeout_s=1,
            retry_base_s=0,
            jitter_fraction=0,
        )
        dispatch_times: list[float] = []

        async def _first_rate_limited(**kwargs):
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            before_dispatch()
            dispatch_times.append(asyncio.get_running_loop().time())
            if len(dispatch_times) == 1:
                raise _HTTPFailure(429, retry_after_s=0.02)
            return _wire_response_for(kwargs)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_first_rate_limited,
        ):
            with budget.scope():
                await router.generate(user="hi")

        assert len(dispatch_times) == 2
        assert dispatch_times[1] - dispatch_times[0] >= 0.02
        assert budget.attempts_used == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [TimeoutError, ConnectionResetError])
    async def test_admitted_attempt_without_retry_scope_retains_unknown(
        self, two_endpoints, failure
    ):
        admitted = []
        unknown = []
        router = FallbackRouter(
            two_endpoints,
            dispatch_admission=admitted.append,
            dispatch_unknown=unknown.append,
        )

        async def lose_response(**kwargs):
            kwargs["_before_dispatch"]()
            raise failure("lost response after admission")

        with (
            patch(
                "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
                side_effect=lose_response,
            ) as post,
            pytest.raises(FallbackDispatchOutcomeUnknown),
        ):
            await router.generate(user="one provider attempt")
        assert post.await_count == 1
        [attempt] = admitted
        assert attempt.primary
        assert unknown == [attempt]

    @pytest.mark.asyncio
    async def test_unknown_post_timeout_does_not_fall_back(self, two_endpoints):
        controller = AdaptiveRecipientController(
            min_concurrency=1,
            max_concurrency=4,
            success_window=1,
            stabilization_s=0,
        )
        router = FallbackRouter(
            two_endpoints,
            profile_id="fixture-profile",
            recipient_controller=controller,
        )
        primary_fingerprint = _recipient_endpoint_fingerprint(two_endpoints[0], "m1")
        budget = LLMOperationRetryBudget(max_physical_attempts=3, timeout_s=1)
        post_count = 0

        async def _success(**kwargs):
            return _ok_response()

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_success,
        ):
            await router.generate(user="first success")
            await router.generate(user="second success")
        assert (
            controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=primary_fingerprint,
            )["limit"]
            == 3
        )

        async def _timeout_after_admission(**kwargs):
            nonlocal post_count
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            before_dispatch()
            post_count += 1
            raise TimeoutError("provider response timed out")

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_timeout_after_admission,
        ):
            with budget.scope(), pytest.raises(FallbackDispatchOutcomeUnknown) as unknown:
                await router.generate(user="hi")

        assert unknown.value.status == "unknown"
        assert budget.attempts_used == 1
        assert post_count == 1
        assert (
            controller.snapshot(
                profile_id="fixture-profile",
                endpoint_fingerprint=primary_fingerprint,
            )["limit"]
            == 1
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [408, 504, 522])
    async def test_gateway_timeout_responses_are_unknown_and_do_not_fall_back(
        self,
        two_endpoints,
        status,
    ):
        router = FallbackRouter(two_endpoints)
        budget = LLMOperationRetryBudget(max_physical_attempts=3, timeout_s=1)
        post_count = 0

        async def _timeout_status_after_admission(**kwargs):
            nonlocal post_count
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            before_dispatch()
            post_count += 1
            raise _HTTPFailure(status)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_timeout_status_after_admission,
        ):
            with budget.scope(), pytest.raises(FallbackDispatchOutcomeUnknown) as unknown:
                await router.generate(user="hi")

        assert unknown.value.status == "unknown"
        assert budget.attempts_used == 1
        assert post_count == 1

    @pytest.mark.asyncio
    async def test_operation_deadline_cancels_inflight_post_as_unknown(self, two_endpoints):
        router = FallbackRouter(two_endpoints)
        budget = LLMOperationRetryBudget(max_physical_attempts=3, timeout_s=0.01)
        post_count = 0

        async def _slow_after_admission(**kwargs):
            nonlocal post_count
            before_dispatch = kwargs.get("_before_dispatch")
            assert before_dispatch is not None
            before_dispatch()
            post_count += 1
            await asyncio.sleep(1)
            return _ok_response()

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_slow_after_admission,
        ):
            with budget.scope(), pytest.raises(FallbackDispatchOutcomeUnknown) as unknown:
                await router.generate(user="hi")

        assert unknown.value.status == "unknown"
        assert budget.attempts_used == 1
        assert post_count == 1

    @pytest.mark.asyncio
    async def test_deadline_expiring_inside_account_admission_refuses_before_post(
        self, two_endpoints
    ):
        def slow_admission(_dispatch):
            # Simulates an exclusive budget lock acquired before the deadline
            # but released only after it has expired.
            time.sleep(0.04)
            return nullcontext()

        router = FallbackRouter(two_endpoints, dispatch_admission=slow_admission)
        budget = LLMOperationRetryBudget(max_physical_attempts=3, timeout_s=0.01)
        sent: list[str] = []

        async def _post_after_admission(**kwargs):
            kwargs["_before_dispatch"]()
            sent.append("sent")
            return _wire_response_for(kwargs)

        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.GatewayLLMClient._post_json",
            side_effect=_post_after_admission,
        ):
            with budget.scope(), pytest.raises(FallbackDispatchUnrun, match="operation_deadline"):
                await router.generate(user="test")

        assert sent == []
        assert budget.attempts_used == 0

    @pytest.mark.parametrize(
        "overrides",
        [
            {"timeout_s": float("inf")},
            {"timeout_s": float("nan")},
            {"retry_base_s": float("nan")},
            {"retry_max_s": float("inf")},
        ],
    )
    def test_retry_budget_refuses_unmeasurable_time(self, overrides):
        settings = {"max_physical_attempts": 3, "timeout_s": 1.0, **overrides}
        with pytest.raises(ValueError, match="llm_retry_budget_time_bounds_invalid"):
            LLMOperationRetryBudget(**settings)

    @pytest.mark.asyncio
    async def test_retry_backoff_remains_bounded_after_many_attempts(self):
        budget = LLMOperationRetryBudget(
            max_physical_attempts=2001,
            timeout_s=10,
            retry_base_s=0.001,
            retry_max_s=1,
            jitter_fraction=0,
        )
        budget._used = 2000
        with patch(
            "polisyos.scientist.orchestration.llm.fallback_router.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep:
            await budget.wait_before_retry(None)
        sleep.assert_awaited_once_with(1)

    @pytest.mark.asyncio
    async def test_async_budget_scope_enforces_deadline_across_logical_operation(self):
        budget = LLMOperationRetryBudget(max_physical_attempts=2, timeout_s=0.01)

        with pytest.raises(TimeoutError):
            async with budget.async_scope():
                await asyncio.sleep(1)

        assert budget.attempts_used == 0
