"""Backend configuration and factory helpers for ``ArtifactStore``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from polisyos.core.observability import MetricsRegistry, PolicyOSTracer

    from ..protocol import ArtifactStore, AsyncArtifactStore
    from ..store import FileSystemCAS
    from .caching_store import CachingArtifactStore
    from .gcs_store import GCSArtifactStore
    from .s3_store import S3ArtifactStore

ArtifactBackend = Literal["filesystem", "s3", "gcs", "cached_s3", "cached_gcs"]
_VALID_BACKENDS = frozenset({"filesystem", "s3", "gcs", "cached_s3", "cached_gcs"})


def _coerce_backend(value: str) -> ArtifactBackend:
    normalized = value.strip()
    if normalized not in _VALID_BACKENDS:
        raise ValueError(f"Unknown CAS backend: {normalized!r}")
    return cast("ArtifactBackend", normalized)


class ArtifactStoreConfig(BaseModel):
    """Declarative CAS backend configuration."""

    model_config = ConfigDict(extra="forbid")

    backend: ArtifactBackend = "filesystem"
    root: str | None = None
    bucket: str | None = None
    prefix: str = "polisyos-cas"
    region: str = "us-east-1"
    local_cache_dir: str | None = None

    @classmethod
    def from_env(cls) -> ArtifactStoreConfig:
        return cls(
            backend=_coerce_backend(os.environ.get("POLISYOS_CAS_BACKEND", "filesystem")),
            root=os.environ.get("POLISYOS_CAS_ROOT"),
            bucket=os.environ.get("POLISYOS_CAS_BUCKET"),
            prefix=os.environ.get("POLISYOS_CAS_PREFIX", "polisyos-cas"),
            region=os.environ.get("POLISYOS_CAS_REGION", "us-east-1"),
            local_cache_dir=os.environ.get("POLISYOS_CAS_LOCAL_CACHE_DIR"),
        )


def _filesystem_store_type() -> type[FileSystemCAS]:
    from ..store import FileSystemCAS

    return FileSystemCAS


def _s3_store_type() -> type[S3ArtifactStore]:
    from .s3_store import S3ArtifactStore

    return S3ArtifactStore


def _gcs_store_type() -> type[GCSArtifactStore]:
    from .gcs_store import GCSArtifactStore

    return GCSArtifactStore


def _caching_store_type() -> type[CachingArtifactStore]:
    from .caching_store import CachingArtifactStore

    return CachingArtifactStore


def build_artifact_store(
    config: ArtifactStoreConfig,
    *,
    metrics: MetricsRegistry | None = None,
    tracer: PolicyOSTracer | None = None,
    tenant_id: str | None = None,
    cell_id: str | None = None,
) -> ArtifactStore:
    """Construct an ``ArtifactStore``, preserving supported explicit custody.

    Explicit tenant/cell ownership is currently supported only by the filesystem
    backend. Other backends refuse that scope instead of silently omitting it.
    """
    if config.backend != "filesystem" and (tenant_id is not None or cell_id is not None):
        raise ValueError("Explicit artifact ownership scope requires the filesystem backend")
    if config.backend == "filesystem":
        filesystem_store = _filesystem_store_type()
        root = Path(config.root) if config.root else Path.cwd() / ".polisyos" / "cas"
        return filesystem_store(
            root, metrics=metrics, tracer=tracer, tenant_id=tenant_id, cell_id=cell_id
        )

    if config.backend == "s3":
        s3_store = _s3_store_type()
        if not config.bucket:
            raise ValueError("ArtifactStoreConfig.bucket is required for s3 backend")
        cache_dir = Path(config.local_cache_dir) if config.local_cache_dir else None
        return s3_store(
            bucket=config.bucket,
            prefix=config.prefix,
            region=config.region,
            local_cache_dir=cache_dir,
            metrics=metrics,
        )

    if config.backend == "gcs":
        gcs_store = _gcs_store_type()
        if not config.bucket:
            raise ValueError("ArtifactStoreConfig.bucket is required for gcs backend")
        cache_dir = Path(config.local_cache_dir) if config.local_cache_dir else None
        return gcs_store(
            bucket=config.bucket,
            prefix=config.prefix,
            local_cache_dir=cache_dir,
            metrics=metrics,
        )

    if config.backend in ("cached_s3", "cached_gcs"):
        if not config.bucket:
            raise ValueError(f"ArtifactStoreConfig.bucket is required for {config.backend} backend")

        filesystem_store = _filesystem_store_type()
        caching_store = _caching_store_type()

        cache_root = (
            Path(config.local_cache_dir)
            if config.local_cache_dir
            else Path.cwd() / ".polisyos" / "cas" / "_cache"
        )
        local = filesystem_store(cache_root, metrics=metrics, tracer=tracer)

        if config.backend == "cached_s3":
            s3_store = _s3_store_type()
            remote: ArtifactStore = s3_store(
                bucket=config.bucket,
                prefix=config.prefix,
                region=config.region,
                metrics=metrics,
            )
        else:
            gcs_store = _gcs_store_type()
            remote = gcs_store(
                bucket=config.bucket,
                prefix=config.prefix,
                metrics=metrics,
            )

        return caching_store(remote=remote, local=local)

    raise ValueError(f"Unknown CAS backend: {config.backend!r}")


def with_ambient_ownership_enforcement_if_supported(store: ArtifactStore) -> ArtifactStore:
    """Return a tenant-guarded store view when the backend supports it.

    Runtime code depends on the backend-agnostic artifact-store protocol. The
    concrete filesystem CAS is the only backend that currently supports ambient
    request-scope ownership checks, so the structural capability check stays in
    the backend factory layer that owns concrete backend knowledge.
    """

    enforcer = getattr(store, "with_ambient_ownership_enforcement", None)
    if not callable(enforcer):
        return store
    return cast("ArtifactStore", enforcer())


def build_async_artifact_store(
    config: ArtifactStoreConfig,
    *,
    metrics: MetricsRegistry | None = None,
    tracer: PolicyOSTracer | None = None,
    timeout_seconds: float | None = None,
    sync_store: ArtifactStore | None = None,
) -> AsyncArtifactStore:
    """Construct an async CAS contract from declarative config plus an optional sync peer."""
    from ..async_store import AsyncArtifactStoreAdapter, AsyncFileSystemArtifactStore
    from ..store import FileSystemCAS

    if config.backend == "filesystem":
        if type.__subclasscheck__(FileSystemCAS, type(sync_store)):
            return AsyncFileSystemArtifactStore(
                cast("FileSystemCAS", sync_store), timeout_seconds=timeout_seconds
            )
        root = Path(config.root) if config.root else Path.cwd() / ".polisyos" / "cas"
        return AsyncFileSystemArtifactStore(
            FileSystemCAS(root, metrics=metrics, tracer=tracer),
            timeout_seconds=timeout_seconds,
        )

    paired_store = sync_store or build_artifact_store(config, metrics=metrics, tracer=tracer)
    return AsyncArtifactStoreAdapter(paired_store, timeout_seconds=timeout_seconds)


def infer_artifact_store_config(store: ArtifactStore) -> ArtifactStoreConfig | None:
    """Best-effort reconstruction of declarative config from a live store.

    This is intentionally conservative: it only returns configurations that can
    be losslessly reconstructed from the store instance and that our bootstrap
    factory knows how to rebuild.
    """
    exporter = getattr(store, "artifact_store_config", None)
    if not callable(exporter):
        return None
    config = exporter()
    if config is None:
        return None
    if isinstance(config, ArtifactStoreConfig):
        return config
    if isinstance(config, dict):
        return ArtifactStoreConfig.model_validate(config)
    return None


def infer_async_artifact_store_config(
    store: AsyncArtifactStore | ArtifactStore,
) -> ArtifactStoreConfig | None:
    """Best-effort reconstruction of declarative config from an async or sync store."""
    exporter = getattr(store, "artifact_store_config", None)
    if callable(exporter):
        config = exporter()
        if isinstance(config, ArtifactStoreConfig):
            return config
        if isinstance(config, dict):
            return ArtifactStoreConfig.model_validate(config)
    sync_store = getattr(store, "store", None)
    if sync_store is not None:
        return infer_artifact_store_config(sync_store)
    return None
