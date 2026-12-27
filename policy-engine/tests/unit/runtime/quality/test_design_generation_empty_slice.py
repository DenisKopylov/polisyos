"""Regression coverage for candidate-only empty lever slices."""

import pytest
from pydantic import ValidationError

from polisyos.runtime.quality.design_generation import LeverSpacePromptSlice


def test_empty_derived_slice_rejects_untrusted_refs_and_self_hash() -> None:
    """Owner labels and a caller hash cannot establish an empty source set."""

    with pytest.raises(
        ValidationError,
        match="lever_space_prompt_slice_empty_source_binding_missing",
    ):
        LeverSpacePromptSlice(
            status="derived",
            content_hash="sha256:" + "a" * 64,
            owner_refs=("owner://caller-supplied", "sha256:" + "b" * 64),
            entries=(),
        )
