from __future__ import annotations

import asyncio

from polisyos.data_forge.domains.catalog.batch import harvester as batch_harvester
from polisyos.data_forge.domains.catalog.batch.source_registry import SourceSpec

_UNICEF_DATAFLOW_ENDPOINT = (
    "https://sdmx.data.unicef.org/ws/public/sdmxapi/rest/dataflow/all/all/latest/"
    "?format=sdmx-2.1&detail=full&references=none"
)

_SDMX_STRUCTURE_XML = b"""\
<mes:Structure
    xmlns:mes="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
    xmlns:str="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
    xmlns:com="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">
  <mes:Header>
    <mes:ID>LOCAL-FIXTURE</mes:ID>
    <mes:Test>true</mes:Test>
  </mes:Header>
  <mes:Structures>
    <str:Dataflows>
      <str:Dataflow id="CHLD_PVTY" agencyID="UNICEF" version="1.0">
        <com:Name xml:lang="en">Child Poverty</com:Name>
        <com:Description xml:lang="en">Synthetic local structure fixture.</com:Description>
      </str:Dataflow>
      <str:Dataflow id="FOREIGN_FLOW" agencyID="OTHER" version="1.0">
        <com:Name xml:lang="en">Outside agency</com:Name>
      </str:Dataflow>
    </str:Dataflows>
  </mes:Structures>
</mes:Structure>
"""


def test_unicef_documented_xml_route_is_read_only_and_parses_dataflows(monkeypatch) -> None:
    requests: list[tuple[str, str, dict[str, str]]] = []

    class _Response:
        status = 200

        async def __aenter__(self) -> _Response:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def read(self) -> bytes:
            return _SDMX_STRUCTURE_XML

    class _Session:
        def __init__(self, *, timeout: object) -> None:
            self.timeout = timeout

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        def get(self, url: str, *, headers: dict[str, str]) -> _Response:
            requests.append(("GET", url, headers))
            return _Response()

        def post(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("SDMX catalog harvest must not upload data")

    monkeypatch.setattr(batch_harvester.aiohttp, "ClientSession", _Session)
    spec = SourceSpec(
        name="unicef",
        family="sdmx",
        wave="D",
        endpoint=_UNICEF_DATAFLOW_ENDPOINT,
        enabled=False,
        connector_id="sdmx.source",
        execution_tier="catalog",
        run_lane="catalog",
        publish_blocking=False,
        agency_prefix="UNICEF",
    )

    rows = asyncio.run(batch_harvester._harvest_sdmx_dataflows(spec, timeout_s=5))

    assert requests == [("GET", _UNICEF_DATAFLOW_ENDPOINT, {"Accept": "application/xml"})]
    assert rows == [
        {
            "id": "CHLD_PVTY",
            "agencyID": "UNICEF",
            "version": "1.0",
            "name": "Child Poverty",
            "description": "Synthetic local structure fixture.",
        }
    ]
