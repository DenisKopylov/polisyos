from pathlib import Path

from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.scholar import SourceSpec
from polisyos.scholar.orchestrator.enrich import _acquire_bytes


def test_bytes_acquisition_preserves_document_role(tmp_path: Path) -> None:
    source = SourceSpec(
        kind="bytes",
        source_locator="fixture:bytes-proposal",
        license="fixture-only",
        mime_hint="text/plain",
        data=b"Amendment proposal: section 4",
        props={"document_role": "amendment_proposal"},
    )

    acquired = _acquire_bytes(source, cas=FileSystemCAS(tmp_path / "cas"), max_bytes=1024)

    assert acquired.doc_source.document_role == "amendment_proposal"
