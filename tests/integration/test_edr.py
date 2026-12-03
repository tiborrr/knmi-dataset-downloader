"""Integration tests against the real KNMI EDR API.

They need an EDR API key in ``KNMI_EDR_API_KEY`` and are skipped without one
(an Open Data API key does not work for EDR).
"""

from __future__ import annotations

import csv
import io
import os
from datetime import UTC, datetime

import pytest

from src.knmi_dataset_downloader import edr_cli
from src.knmi_dataset_downloader.edr import (
    DEFAULT_EDR_COLLECTION,
    EDR_API_KEY_ENV,
    EdrClient,
    EdrError,
)

API_KEY = os.environ.get(EDR_API_KEY_ENV, "")
needs_key = pytest.mark.skipif(not API_KEY, reason=f"{EDR_API_KEY_ENV} is not set")

# A summer hour at Heino: the sun is up, so qg > 0.
START = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
END = datetime(2024, 6, 1, 13, 0, tzinfo=UTC)


async def test_wrong_key_is_rejected_with_clear_message() -> None:
    async with EdrClient("not-a-valid-key") as client:
        with pytest.raises(EdrError, match="EDR API"):
            _ = await client.list_collections()


@needs_key
async def test_metadata() -> None:
    async with EdrClient(API_KEY) as client:
        collections = {c.id: c for c in await client.list_collections()}
        ten_minute = collections[DEFAULT_EDR_COLLECTION]
        assert "locations" in ten_minute.data_queries
        assert ten_minute.start == datetime(2012, 1, 1, tzinfo=UTC)

        heino = await client.find_station("278")
        assert heino.id == "0-20000-0-06278"
        assert heino.name == "Heino"

        qg = await client.find_parameter("qg")
        assert qg.unit == "W/m²"


@needs_key
async def test_heino_solar_radiation() -> None:
    async with EdrClient(API_KEY) as client:
        series = await client.get_timeseries("Heino", ["qg"], START, END)
    assert series.times[0] == START
    assert series.times[-1] == END
    assert len(series.times) == 7
    values = series.values["qg"]
    assert all(v is not None and v > 0 for v in values)


@needs_key
async def test_cli_series_csv() -> None:
    out = io.StringIO()
    code = await edr_cli.run(
        [
            "--api-key",
            API_KEY,
            "series",
            "--station",
            "Heino",
            "-p",
            "qg,ss",
            "-s",
            START.isoformat(),
            "-e",
            END.isoformat(),
        ],
        out,
    )
    assert code == 0
    rows = list(csv.DictReader(io.StringIO(out.getvalue())))
    assert len(rows) == 7
    assert rows[0]["time"] == "2024-06-01T12:00:00Z"
    assert rows[0]["station_name"] == "Heino"
    assert float(rows[0]["qg"]) > 0
