"""Verify the selected installed N6 wheel at the build-profile boundary."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from polisyos.runtime.quality import _installed_n6_build_profile as installed_profile


def test_installed_n6_empty_uv_archive_hash_checks_retained_wheel_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path.resolve() / "selected wheel.whl"
    content = b"selected wheel bytes"
    wheel.write_bytes(content)
    metadata = json.dumps({"url": wheel.as_uri(), "archive_info": {}}).encode()
    fence = installed_profile._direct_wheel_fence(metadata, content)
    assert len(fence) == 1 and fence[0][0] == wheel

    key = ("selected",)
    observed = installed_profile.InstalledN6Snapshot(
        root=tmp_path,
        input_key=key,
        identity="component-test-only",
        installed_record_sha256="component-test-only",
        member_count=1,
        source_census_rule="component-test-only",
        source_census_sha256="component-test-only",
        source_census_path_count=1,
        source_census_path_set_sha256="component-test-only",
        source_census_limitations=(),
        members=frozenset(),
        fence=fence,
        binding_objects=(),
        binding_codes=(),
    )

    def reject_reread(*args: object, **kwargs: object) -> None:
        pytest.fail("an unchanged installed observation streamed the retained wheel again")

    with monkeypatch.context() as patch:
        patch.setattr(installed_profile.hashlib, "file_digest", reject_reread)
        assert observed.remains_bound(root=tmp_path, input_key=key, bindings=())
    # The control changes bytes while holding size fixed; existence and size
    # alone cannot preserve the selected wheel's identity.
    replacement = bytes(reversed(content))
    assert len(replacement) == len(content)
    assert hashlib.sha256(replacement).digest() != hashlib.sha256(content).digest()
    wheel.write_bytes(replacement)
    assert wheel.stat().st_size == len(content)
    with pytest.raises(ValueError, match="install_wheel_bytes_mismatch"):
        installed_profile._direct_wheel_fence(metadata, content)
    assert not observed.remains_bound(root=tmp_path, input_key=key, bindings=())
    wheel.unlink()
    with pytest.raises(OSError, match="install_wheel_unavailable"):
        installed_profile._direct_wheel_fence(metadata, content)
    with pytest.raises(ValueError, match="install_wheel_location_invalid"):
        installed_profile._direct_wheel_fence(
            b'{"url":"https://example.invalid/selected.whl","archive_info":{}}', content
        )
    digest = hashlib.sha256(content).hexdigest()
    declared_hash = json.dumps(
        {"url": wheel.as_uri(), "archive_info": {"hashes": {"sha256": digest}}}
    ).encode()
    assert installed_profile._direct_wheel_fence(declared_hash, content) == ()
