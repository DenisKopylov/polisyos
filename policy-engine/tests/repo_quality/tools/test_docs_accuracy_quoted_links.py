from __future__ import annotations

import pytest

from tools.quality.validation.check_docs_accuracy import markdown_link_targets


def test_multiline_link_label_in_blockquote_resolves() -> None:
    text = (
        "> Continue to [Read In This\n"
        "> Order](#read-in-this-order) without running bootstrap again.\n"
    )

    assert markdown_link_targets(text) == [(1, "#read-in-this-order")]


def test_multiline_link_destination_in_blockquote_remains_unrun() -> None:
    text = "> [Target](\n> missing.md\n> )\n"

    with pytest.raises(ValueError, match="unsupported multiline Markdown link destination/title"):
        markdown_link_targets(text)
