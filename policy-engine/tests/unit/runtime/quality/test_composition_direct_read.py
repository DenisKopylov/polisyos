"""Keep the direct S5 artifact bound separate from the participant budget."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict

from polisyos.core.artifacts import (
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
)
from polisyos.runtime.quality.design_axes import executed_composition as owner

if TYPE_CHECKING:
    from pathlib import Path


class _SelectedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ARTIFACT_KIND: ClassVar[str] = "test.composition_direct"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "test.CompositionDirect"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    value: str


def test_selected_artifact_is_read_under_its_own_byte_bound(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    selected = store.put_json(
        {"value": "a selected value longer than one byte"},
        PutOptions(
            kind=_SelectedModel.ARTIFACT_KIND,
            media_type=_SelectedModel.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=_SelectedModel.ARTIFACT_SCHEMA_NAME, version="1.0"),
        ),
        return_selected_profile=True,
    )
    capacity = CoreJsonReadLimits(
        max_bytes=1024, max_depth=8, max_elements=64, max_manifest_bytes=65536
    )
    assert owner._direct_model(_SelectedModel, store, selected, capacity).value.startswith("a")
    tiny = CoreJsonReadLimits(max_bytes=1, max_depth=8, max_elements=64, max_manifest_bytes=65536)
    with pytest.raises(CoreJsonReadBoundsRefusalError):
        owner._direct_model(_SelectedModel, store, selected, tiny)
    missing_selection = selected.model_copy(update={"manifest_profile_sha256": None})
    with pytest.raises(ValueError, match="selection_required"):
        owner._direct_model(_SelectedModel, store, missing_selection, capacity)
