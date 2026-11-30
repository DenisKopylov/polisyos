"""Tests for ArtifactStoreConfig and build_artifact_store factory."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.async_store import AsyncFileSystemArtifactStore
from polisyos.core.artifacts.backends.caching_store import CachingArtifactStore
from polisyos.core.artifacts.backends.config import (
    ArtifactStoreConfig,
    build_artifact_store,
    build_async_artifact_store,
    infer_artifact_store_config,
    infer_async_artifact_store_config,
)
from polisyos.core.artifacts.backends.gcs_store import GCSArtifactStore
from polisyos.core.artifacts.backends.s3_store import S3ArtifactStore
from polisyos.core.artifacts.ownership import ArtifactOwnershipError
from polisyos.core.artifacts.protocol import ArtifactStore, AsyncArtifactStore
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions

if TYPE_CHECKING:
    from pathlib import Path


class _TracerStub:
    pass


class _MetricsStub:
    pass


class TestArtifactStoreConfig:
    def test_default_backend(self):
        cfg = ArtifactStoreConfig()
        assert cfg.backend == "filesystem"

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            ArtifactStoreConfig(backend="filesystem", unknown_field="x")

    def test_from_env_defaults(self, monkeypatch):
        monkeypatch.delenv("POLISYOS_CAS_BACKEND", raising=False)
        monkeypatch.delenv("POLISYOS_CAS_BUCKET", raising=False)
        cfg = ArtifactStoreConfig.from_env()
        assert cfg.backend == "filesystem"
        assert cfg.bucket is None

    def test_from_env_s3(self, monkeypatch):
        monkeypatch.setenv("POLISYOS_CAS_BACKEND", "s3")
        monkeypatch.setenv("POLISYOS_CAS_BUCKET", "my-bucket")
        monkeypatch.setenv("POLISYOS_CAS_REGION", "eu-west-1")
        cfg = ArtifactStoreConfig.from_env()
        assert cfg.backend == "s3"
        assert cfg.bucket == "my-bucket"
        assert cfg.region == "eu-west-1"

    def test_from_env_rejects_unknown_backend(self, monkeypatch):
        monkeypatch.setenv("POLISYOS_CAS_BACKEND", "mystery")
        with pytest.raises(ValueError, match="Unknown CAS backend"):
            ArtifactStoreConfig.from_env()


class TestBuildArtifactStore:
    def test_filesystem_backend_preserves_tenant_and_cell_custody(self, tmp_path: Path):
        config = ArtifactStoreConfig(backend="filesystem", root=str(tmp_path / "cas"))
        owner = build_artifact_store(config, tenant_id="tenant-a", cell_id="cell-a")
        reference = owner.put_bytes(
            b"custodied bytes",
            ArtifactWriteOptions(
                kind="test.factory_custody", media_type="application/octet-stream"
            ),
        )
        reopened = build_artifact_store(config, tenant_id="tenant-a", cell_id="cell-a")
        assert reopened.get_bytes(reference.artifact_id) == b"custodied bytes"

        for tenant_id, cell_id in (("tenant-b", "cell-a"), ("tenant-a", "cell-b")):
            other = build_artifact_store(config, tenant_id=tenant_id, cell_id=cell_id)
            with pytest.raises(ArtifactOwnershipError):
                other.get_bytes(reference.artifact_id)

    def test_non_filesystem_backend_rejects_explicit_ownership_scope(self):
        config = ArtifactStoreConfig(backend="s3", bucket="must-not-open")
        with pytest.raises(ValueError, match=r"ownership scope.*filesystem"):
            build_artifact_store(config, tenant_id="tenant-a", cell_id="cell-a")

    def test_filesystem_backend(self, tmp_path: Path):
        cfg = ArtifactStoreConfig(backend="filesystem", root=str(tmp_path / "cas"))
        store = build_artifact_store(cfg)
        assert isinstance(store, FileSystemCAS)
        assert isinstance(store, ArtifactStore)

    def test_filesystem_backend_receives_injected_providers(self, tmp_path: Path):
        cfg = ArtifactStoreConfig(backend="filesystem", root=str(tmp_path / "cas"))
        metrics = _MetricsStub()
        tracer = _TracerStub()

        store = build_artifact_store(cfg, metrics=metrics, tracer=tracer)

        assert isinstance(store, FileSystemCAS)
        assert store._metrics is metrics
        assert store._tracer is tracer

    def test_filesystem_backend_uses_default_observability_helpers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tracer = _TracerStub()
        metrics = _MetricsStub()
        monkeypatch.setattr(
            "polisyos.core.artifacts.store.is_hpc_observability_enabled",
            lambda: True,
        )
        monkeypatch.setattr(
            "polisyos.core.artifacts.store._default_tracer",
            lambda: tracer,
        )
        monkeypatch.setattr(
            "polisyos.core.artifacts.store._default_metrics",
            lambda: metrics,
        )
        monkeypatch.setattr(
            "polisyos.core.artifacts.store.get_tracer",
            lambda: (_ for _ in ()).throw(
                AssertionError("default tracer helper should isolate direct tracer lookup")
            ),
        )
        monkeypatch.setattr(
            "polisyos.core.artifacts.store.get_metrics",
            lambda: (_ for _ in ()).throw(
                AssertionError("default metrics helper should isolate direct metrics lookup")
            ),
        )

        store = FileSystemCAS(tmp_path / "cas")

        assert store._tracer is tracer
        assert store._metrics is metrics

    def test_s3_backend_requires_bucket(self):
        cfg = ArtifactStoreConfig(backend="s3")
        with pytest.raises(ValueError, match="bucket"):
            build_artifact_store(cfg)

    def test_gcs_backend_requires_bucket(self):
        cfg = ArtifactStoreConfig(backend="gcs")
        with pytest.raises(ValueError, match="bucket"):
            build_artifact_store(cfg)

    @pytest.mark.parametrize("backend", [pytest.param("cached_s3"), pytest.param("cached_gcs")])
    def test_cached_remote_backend_requires_bucket_before_cache_initialization(
        self,
        backend: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        local_cache = tmp_path / "cache"
        config = ArtifactStoreConfig(
            backend=backend,
            local_cache_dir=str(local_cache),
        )
        constructor_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

        def unexpected_cache_construction(*args: object, **kwargs: object) -> None:
            constructor_calls.append((args, kwargs))
            raise AssertionError("invalid cached backend must not construct a local CAS")

        monkeypatch.setattr(
            "polisyos.core.artifacts.store.FileSystemCAS",
            unexpected_cache_construction,
        )

        with pytest.raises(ValueError, match=f"bucket is required for {backend} backend"):
            build_artifact_store(config)

        assert constructor_calls == []
        assert not local_cache.exists()

    @pytest.mark.parametrize("backend", [pytest.param("cached_s3"), pytest.param("cached_gcs")])
    def test_cached_remote_backend_builds_real_cache_wrapper(
        self,
        backend: str,
        tmp_path: Path,
    ) -> None:
        local_cache = tmp_path / "cache"
        config = ArtifactStoreConfig(
            backend=backend,
            bucket="fixture-bucket",
            local_cache_dir=str(local_cache),
        )

        store = build_artifact_store(config)

        assert isinstance(store, CachingArtifactStore)
        assert isinstance(store._local, FileSystemCAS)
        assert local_cache.is_dir()
        if backend == "cached_s3":
            assert type(store._remote) is S3ArtifactStore
            assert store._remote._bucket == "fixture-bucket"
        else:
            assert type(store._remote) is GCSArtifactStore
            assert store._remote._bucket_name == "fixture-bucket"

    def test_unknown_backend_raises(self):
        cfg = ArtifactStoreConfig.__new__(ArtifactStoreConfig)
        object.__setattr__(cfg, "backend", "unknown")
        object.__setattr__(cfg, "root", None)
        object.__setattr__(cfg, "bucket", None)
        object.__setattr__(cfg, "prefix", "x")
        object.__setattr__(cfg, "region", "x")
        object.__setattr__(cfg, "local_cache_dir", None)
        with pytest.raises(ValueError, match="Unknown CAS backend"):
            build_artifact_store(cfg)

    def test_infer_artifact_store_config_for_filesystem(self, tmp_path: Path) -> None:
        store = FileSystemCAS(tmp_path / "cas")

        inferred = infer_artifact_store_config(store)

        assert inferred == ArtifactStoreConfig(
            backend="filesystem",
            root=str(tmp_path / "cas"),
        )

    def test_build_async_artifact_store_for_filesystem(self, tmp_path: Path) -> None:
        cfg = ArtifactStoreConfig(backend="filesystem", root=str(tmp_path / "cas"))

        async_store = build_async_artifact_store(cfg)

        assert isinstance(async_store, AsyncArtifactStore)
        assert infer_async_artifact_store_config(async_store) == cfg

    def test_build_async_artifact_store_checks_the_native_filesystem_peer_type(
        self, tmp_path: Path
    ) -> None:
        class FilesystemPeer(FileSystemCAS):
            pass

        cfg = ArtifactStoreConfig(backend="filesystem", root=str(tmp_path / "fallback"))
        peer = FilesystemPeer(tmp_path / "peer")
        reused = build_async_artifact_store(cfg, sync_store=peer)
        assert isinstance(reused, AsyncFileSystemArtifactStore)
        assert reused.store is peer

        observed: list[str] = []

        class ForeignPeer:
            @property
            def __class__(self) -> type[FileSystemCAS]:
                observed.append("class")
                return FileSystemCAS

        supplied = cast("ArtifactStore", ForeignPeer())
        fallback = build_async_artifact_store(cfg, sync_store=supplied)
        assert isinstance(fallback, AsyncFileSystemArtifactStore)
        assert infer_async_artifact_store_config(fallback) == cfg
        assert observed == []
