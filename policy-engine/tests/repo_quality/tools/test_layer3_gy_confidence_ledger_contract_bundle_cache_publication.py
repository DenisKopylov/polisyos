"""Keep a bundle out of the warm cache until its post-derivation fence passes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from polisyos.runtime.quality.authority import (
    ConsumedInputMember,
    SameInputClosure,
    seal_consumed_input_set,
)
from tools.quality.validation import layer3_gy_confidence_ledger_contract as adapter


def _sealed_inputs(identity: str) -> object:
    closure = SameInputClosure(
        closure_id="n11-bundle-cache-publication",
        status="closed",
        run_id="n11-bundle-cache-publication",
        job_id="owner-bundle",
        tenant_id="policy-engine",
        closure_sha256="sha256:" + "c" * 64,
    )
    return seal_consumed_input_set(
        closure=closure,
        purpose="declared_basis_cache_equality",
        members=(
            ConsumedInputMember(
                member_id="derived-owner-input",
                member_kind="environment",
                declared_identity=identity,
                resolved_identity=identity,
                predicate_class="recomputed",
            ),
        ),
    )


@dataclass(frozen=True)
class _TinyProjection:
    """Small dataclass output consumed by the real bundle cache builder."""

    producer: str
    ordinal: int


@pytest.fixture
def isolated_owner_bundle_cache() -> object:
    adapter.clear_owner_bundle_cache()
    yield
    adapter.clear_owner_bundle_cache()


def test_bundle_is_published_only_after_post_fence_and_warm_hit_reopens_fences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_owner_bundle_cache: object,
) -> None:
    """Post-fence drift discards the candidate; retry recomputes before warm reuse."""

    catalog = tmp_path / "catalog.json"
    l5 = tmp_path / "l5.json"
    catalog.write_text("{}", encoding="utf-8")
    l5.write_text("{}", encoding="utf-8")

    stable_inputs = _sealed_inputs("sha256:" + "1" * 64)
    drifted_inputs = _sealed_inputs("sha256:" + "2" * 64)
    input_derivations = iter(
        (
            stable_inputs,
            drifted_inputs,
            stable_inputs,
            stable_inputs,
            stable_inputs,
            stable_inputs,
        )
    )
    input_reads: list[object] = []

    def owner_inputs(*_args: object, **_kwargs: object) -> object:
        value = next(input_derivations)
        input_reads.append(value)
        return value

    producer_calls: list[str] = []

    def recompute_n10(_root: Path) -> dict[str, object]:
        producer_calls.append("n10")
        return {"ordinal": len(producer_calls)}

    def recompute_n13b(
        _root: Path,
        *,
        catalog_path: Path,
        l5_path: Path,
    ) -> object:
        assert catalog_path == catalog.resolve()
        assert l5_path == l5.resolve()
        producer_calls.append("n13b")
        return object()

    monkeypatch.setattr(adapter, "_owner_consumed_input_set", owner_inputs)
    monkeypatch.setattr(adapter, "_recompute_n10_capstone", recompute_n10)
    monkeypatch.setattr(adapter, "_recompute_n13b_contract", recompute_n13b)
    monkeypatch.setattr(
        adapter,
        "_project_n10",
        lambda value: _TinyProjection("n10", int(value["ordinal"])),
    )
    monkeypatch.setattr(
        adapter,
        "_project_n13b",
        lambda **_kwargs: _TinyProjection("n13b", len(producer_calls)),
    )

    with pytest.raises(adapter.OwnerProjectionError) as drift:
        adapter.load_owner_bundle(
            tmp_path,
            catalog_path=catalog,
            l5_path=l5,
        )
    assert drift.value.code == "consumed_input_member_substituted"
    after_drift = adapter.owner_bundle_cache_stats()

    retried = adapter.load_owner_bundle(
        tmp_path,
        catalog_path=catalog,
        l5_path=l5,
    )
    calls_after_retry = tuple(producer_calls)
    warm = adapter.load_owner_bundle(
        tmp_path,
        catalog_path=catalog,
        l5_path=l5,
    )

    observed = {
        "cache_size_after_drift": after_drift["currsize"],
        "calls_after_retry": calls_after_retry,
        "calls_after_warm_hit": tuple(producer_calls),
        "fence_reads": len(input_reads),
        "warm_hit_reused_bundle": warm is retried,
    }
    expected = {
        "cache_size_after_drift": 0,
        "calls_after_retry": ("n10", "n13b", "n10", "n13b"),
        "calls_after_warm_hit": ("n10", "n13b", "n10", "n13b"),
        "fence_reads": 6,
        "warm_hit_reused_bundle": True,
    }
    assert observed == expected
