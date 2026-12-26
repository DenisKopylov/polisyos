from pathlib import Path

from polisyos.core.contracts.scholar import SourceSpec
from polisyos.scholar.discover.local_files import read_local_file


def test_local_file_acquisition_preserves_document_role(tmp_path: Path) -> None:
    path = tmp_path / "proposal.txt"
    path.write_text("Amendment proposal: section 4", encoding="utf-8")
    source = SourceSpec(
        kind="local_file",
        source_locator="fixture:local-proposal",
        license="fixture-only",
        path=str(path),
        props={"document_role": "amendment_proposal"},
    )

    acquired = read_local_file(source, max_bytes=1024)

    assert acquired.doc_source.document_role == "amendment_proposal"


def test_local_file_acquisition_preserves_input_bytes_and_source_locator(tmp_path: Path) -> None:
    path = tmp_path / "observations.txt"
    expected_bytes = b"metric,year,region,value,unit\nTEST.A,2024,USA,1.5,KG\n"
    path.write_bytes(expected_bytes)
    source = SourceSpec(
        kind="local_file",
        source_locator="fixture:local-observation-snapshot",
        license="fixture-only",
        path=str(path),
    )

    acquired = read_local_file(source, max_bytes=1024)

    assert acquired.raw_bytes == expected_bytes
    assert acquired.source_identity == "fixture:local-observation-snapshot"
    assert acquired.doc_source.source_locator == "fixture:local-observation-snapshot"
    assert acquired.mime == "text/plain"
