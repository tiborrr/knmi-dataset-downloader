from __future__ import annotations

import io
import itertools
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from src.knmi_dataset_downloader import edr_cli
from src.knmi_dataset_downloader.dataset import _filename_stamp  # pyright: ignore[reportPrivateUsage]
from src.knmi_dataset_downloader.edr import (
    MAX_DATAPOINTS_PER_REQUEST,
    AmbiguousMatchError,
    EdrClient,
    EdrError,
    NotFoundError,
    Parameter,
    Station,
    TimeSeries,
    match_parameter,
    match_station,
    parse_collection,
    parse_coverage,
    parse_duration,
    parse_parameters,
    parse_stations,
    search_parameters,
    split_time_range,
    timeseries_to_json,
    write_csv,
)

COLLECTION = "10-minute-in-situ-meteorological-observations"
NO_DATA = "The query returned no data for the selected stations."

COLLECTION_JSON: dict[str, Any] = {
    "id": COLLECTION,
    "title": "Near real-time 10-minute observations",
    "description": "10-minute observations",
    "data_queries": {"position": {}, "area": {}, "cube": {}, "locations": {}},
    "extent": {
        "temporal": {
            "interval": [["2012-01-01T00:00:00Z", "2026-12-03T16:20:00Z"]],
            "values": ["R784899/2012-01-01T00:00:00Z/PT10M"],
        }
    },
    "parameter_names": {
        "qg": {
            "type": "Parameter",
            "label": "Global Solar Radiation Mean",
            "description": "Past 10 minute mean global solar radiation",
            "unit": {"label": "watt per square meter", "symbol": {"value": "W/m²"}},
        },
        "ss": {
            "type": "Parameter",
            "label": {"en": "Sunshine Duration"},
            "description": {"en": "Past 10 minute duration of sunshine"},
            "unit": {"label": {"en": "minute"}, "symbol": "min"},
        },
        "Q1H": {
            "label": "Global Solar Radiation 1 Hour Sum",
            "description": "Past hour sum of global solar radiation",
            "unit": {"symbol": {"value": "J/cm²"}},
        },
    },
}


def _feature(wigos: str, name: str, wmo: str) -> dict[str, Any]:
    return {
        "type": "Feature",
        "id": wigos,
        "geometry": {"type": "Point", "coordinates": [6.2589, 52.4344]},
        "properties": {"name": name, "wmoId": wmo, "type": "Meteo site"},
    }


LOCATIONS_JSON: dict[str, Any] = {
    "type": "FeatureCollection",
    "features": [
        _feature("0-20000-0-06278", "Heino", "06278"),
        _feature("0-20000-0-06260", "De Bilt", "06260"),
        _feature("0-20000-0-06240", "Schiphol Airport", "06240"),
        _feature("0-20000-0-06380", "Maastricht Airport", "06380"),
        _feature("0-20000-0-78990", "Bonaire Airport", "78990"),
    ],
}


def _coverage(
    times: list[str], values: dict[str, list[float | None]]
) -> dict[str, Any]:
    return {
        "type": "CoverageCollection",
        "coverages": [
            {
                "type": "Coverage",
                "domain": {"axes": {"t": {"values": times}}},
                "ranges": {
                    name: {"type": "NdArray", "values": vals}
                    for name, vals in values.items()
                },
            }
        ],
    }


STATIONS = parse_stations(LOCATIONS_JSON)
PARAMETERS = parse_parameters(COLLECTION_JSON)


# --- parsing ------------------------------------------------------------------


def test_parse_collection_reads_extent_and_step() -> None:
    c = parse_collection(COLLECTION_JSON)
    assert c.id == COLLECTION
    assert c.start == datetime(2012, 1, 1, tzinfo=UTC)
    assert c.end == datetime(2026, 12, 3, 16, 20, tzinfo=UTC)
    assert c.step == timedelta(minutes=10)
    assert c.data_queries == ("position", "area", "cube", "locations")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("PT10M", timedelta(minutes=10)),
        ("PT1H", timedelta(hours=1)),
        ("P1D", timedelta(days=1)),
        ("P1M", timedelta(days=28)),
        ("P1Y", timedelta(days=365)),
        ("P", None),
        ("nonsense", None),
    ],
)
def test_parse_duration(value: str, expected: timedelta | None) -> None:
    assert parse_duration(value) == expected


def test_parse_parameters_handles_plain_and_localised_labels() -> None:
    by_name = {p.name: p for p in PARAMETERS}
    assert by_name["qg"].unit == "W/m²"
    assert by_name["qg"].label == "Global Solar Radiation Mean"
    assert by_name["ss"].unit == "min"
    assert by_name["ss"].label == "Sunshine Duration"
    assert [p.name for p in PARAMETERS] == ["Q1H", "qg", "ss"]


def test_parse_stations_and_knmi_number() -> None:
    heino = STATIONS[0]
    assert heino.id == "0-20000-0-06278"
    assert heino.name == "Heino"
    assert heino.number == 278
    assert (heino.latitude, heino.longitude) == (52.4344, 6.2589)
    bonaire = STATIONS[-1]
    assert bonaire.number is None


def test_parse_coverage_keeps_nulls_and_missing_parameters() -> None:
    data = _coverage(
        ["2026-12-03T06:00:00Z", "2026-12-03T06:10:00Z"],
        {"qg": [0.0, None]},
    )
    result = parse_coverage(data, ["qg", "ss"])
    t0 = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 3, 6, 10, tzinfo=UTC)
    assert result == {t0: {"qg": 0.0, "ss": None}, t1: {"qg": None, "ss": None}}


# --- matching -----------------------------------------------------------------


@pytest.mark.parametrize(
    "query", ["Heino", "heino", " HEI ", "278", "06278", "0-20000-0-06278"]
)
def test_match_station_finds_heino(query: str) -> None:
    assert match_station(STATIONS, query).id == "0-20000-0-06278"


def test_match_station_exact_name_beats_substring() -> None:
    stations = [*STATIONS, Station("x", "De Bilt Noord", "06999", 0.0, 0.0)]
    assert match_station(stations, "de bilt").id == "0-20000-0-06260"


def test_match_station_ambiguous_lists_candidates() -> None:
    with pytest.raises(AmbiguousMatchError, match="Schiphol Airport"):
        _ = match_station(STATIONS, "airport")


@pytest.mark.parametrize("query", ["Utrecht", "999", "6278", ""])
def test_match_station_not_found(query: str) -> None:
    with pytest.raises(NotFoundError):
        _ = match_station(STATIONS, query)


def test_match_parameter_exact_then_case_insensitive() -> None:
    assert match_parameter(PARAMETERS, "qg").name == "qg"
    assert match_parameter(PARAMETERS, "QG").name == "qg"
    assert match_parameter(PARAMETERS, "q1h").name == "Q1H"


def test_match_parameter_prefers_exact_over_case_collision() -> None:
    params = [Parameter("Tx", "a", "", ""), Parameter("tx", "b", "", "")]
    assert match_parameter(params, "tx").label == "b"
    with pytest.raises(AmbiguousMatchError):
        _ = match_parameter(params, "TX")


def test_match_parameter_not_found_suggests() -> None:
    with pytest.raises(NotFoundError, match=r"Did you mean: .*qg"):
        _ = match_parameter(PARAMETERS, "radiation")


def test_search_parameters_matches_description() -> None:
    assert [p.name for p in search_parameters(PARAMETERS, "sunshine")] == ["ss"]


# --- chunking -----------------------------------------------------------------


def test_split_time_range_stays_below_limit() -> None:
    start = datetime(2012, 1, 1, tzinfo=UTC)
    end = datetime(2026, 1, 1, tzinfo=UTC)
    step = timedelta(minutes=10)
    chunks = split_time_range(start, end, step, parameter_count=8)
    assert chunks[0][0] == start
    assert chunks[-1][1] == end
    for (a_start, a_end), (b_start, _) in itertools.pairwise(chunks):
        assert a_end == b_start
        assert a_start < a_end
    for chunk_start, chunk_end in chunks:
        points = (chunk_end - chunk_start) // step + 1  # both ends inclusive
        assert points * 8 <= MAX_DATAPOINTS_PER_REQUEST


def test_split_time_range_single_chunk_and_errors() -> None:
    t = datetime(2026, 1, 1, tzinfo=UTC)
    assert split_time_range(t, t, timedelta(minutes=10), 1) == [(t, t)]
    with pytest.raises(ValueError, match="end"):
        _ = split_time_range(t, t - timedelta(1), timedelta(minutes=10), 1)


# --- client (mocked HTTP) -----------------------------------------------------


class FakeEdr:
    """Mock EDR API: serves metadata and a 10-minute qg/ss series."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status_for_series: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/edr/v1")
        if path == "/collections":
            return httpx.Response(200, json={"collections": [COLLECTION_JSON]})
        if path == f"/collections/{COLLECTION}":
            return httpx.Response(200, json=COLLECTION_JSON)
        if path == f"/collections/{COLLECTION}/locations":
            return httpx.Response(200, json=LOCATIONS_JSON)
        if path.startswith(f"/collections/{COLLECTION}/locations/"):
            if self.status_for_series is not None:
                return httpx.Response(
                    self.status_for_series,
                    json={"detail": NO_DATA},
                )
            return self._series(request)
        return httpx.Response(404, json={"detail": "not found"})

    @staticmethod
    def _series(request: httpx.Request) -> httpx.Response:
        names = request.url.params["parameter-name"].split(",")
        start_s, end_s = request.url.params["datetime"].split("/")
        start = datetime.fromisoformat(start_s)
        end = datetime.fromisoformat(end_s)
        # Only return the first and last time stamp of each chunk, enough to
        # check merging and boundary de-duplication.
        times = [start, end] if end > start else [start]
        # qg = hour of the time stamp; ss = hour, then a missing value.
        series: dict[str, list[float | None]] = {
            "qg": [float(t.hour) for t in times],
            "ss": [float(start.hour), None],
        }
        values = {n: series[n][: len(times)] for n in names}
        stamps = [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in times]
        return httpx.Response(200, json=_coverage(stamps, values))

    def client(self) -> EdrClient:
        return EdrClient("test-key", transport=httpx.MockTransport(self.handler))


async def test_get_timeseries_by_name_sends_key_and_query() -> None:
    fake = FakeEdr()
    async with fake.client() as client:
        series = await client.get_timeseries(
            "Heino",
            ["qg", "SS"],
            datetime(2026, 11, 26, 6, 0),  # naive: UTC
            datetime(2026, 12, 3, 18, 0, tzinfo=UTC),
        )
    series_requests = [r for r in fake.requests if "/locations/" in r.url.path]
    assert len(series_requests) == 1
    request = series_requests[0]
    assert request.headers["Authorization"] == "test-key"
    assert request.url.path.endswith("/locations/0-20000-0-06278")
    assert request.url.params["parameter-name"] == "qg,ss"
    assert request.url.params["datetime"] == "2026-11-26T06:00:00Z/2026-12-03T18:00:00Z"
    assert series.station.name == "Heino"
    assert [p.name for p in series.parameters] == ["qg", "ss"]
    assert series.times == [
        datetime(2026, 11, 26, 6, 0, tzinfo=UTC),
        datetime(2026, 12, 3, 18, 0, tzinfo=UTC),
    ]
    assert series.values["ss"] == [6.0, None]


async def test_get_timeseries_chunks_long_ranges_and_merges() -> None:
    fake = FakeEdr()
    start = datetime(2012, 1, 1, tzinfo=UTC)
    end = datetime(2026, 1, 1, tzinfo=UTC)
    async with fake.client() as client:
        series = await client.get_timeseries("278", ["qg"], start, end)
    series_requests = [r for r in fake.requests if "/locations/" in r.url.path]
    assert len(series_requests) == len(
        split_time_range(start, end, timedelta(minutes=10), 1)
    )
    assert len(series_requests) > 1
    # Shared chunk boundaries appear once.
    assert len(series.times) == len(set(series.times)) == len(series_requests) + 1
    assert series.times == sorted(series.times)
    assert series.times[0] == start
    assert series.times[-1] == end
    # Metadata is fetched once, not per chunk.
    assert sum(r.url.path.endswith(COLLECTION) for r in fake.requests) == 1


async def test_get_timeseries_no_data_is_empty() -> None:
    fake = FakeEdr()
    fake.status_for_series = 404
    async with fake.client() as client:
        series = await client.get_timeseries(
            "Heino", ["qg"], datetime(2026, 1, 1), datetime(2026, 1, 2)
        )
    assert series.times == []
    assert series.values == {"qg": []}


async def test_forbidden_explains_separate_key() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403, json={"message": "Access to this API has been disallowed"}
        )

    async with EdrClient("wrong", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(EdrError, match="own API key"):
            _ = await client.list_collections()


async def test_other_errors_include_detail() -> None:
    fake = FakeEdr()
    fake.status_for_series = 400
    async with fake.client() as client:
        with pytest.raises(EdrError, match="HTTP 400"):
            _ = await client.get_timeseries(
                "Heino", ["qg"], datetime(2026, 1, 1), datetime(2026, 1, 2)
            )


# --- output -------------------------------------------------------------------


def _small_series() -> TimeSeries:
    station = STATIONS[0]
    times = [
        datetime(2026, 12, 3, 6, 0, tzinfo=UTC),
        datetime(2026, 12, 3, 6, 10, tzinfo=UTC),
    ]
    by_name = {p.name: p for p in PARAMETERS}
    return TimeSeries(
        collection=COLLECTION,
        station=station,
        parameters=[by_name["qg"], by_name["ss"]],
        times=times,
        values={"qg": [0.0, 12.5], "ss": [None, 3.0]},
    )


def test_write_csv() -> None:
    out = io.StringIO()
    write_csv(_small_series(), out)
    assert out.getvalue().splitlines() == [
        "time,station_id,station_name,qg,ss",
        "2026-12-03T06:00:00Z,0-20000-0-06278,Heino,0.0,",
        "2026-12-03T06:10:00Z,0-20000-0-06278,Heino,12.5,3.0",
    ]


def test_timeseries_to_json() -> None:
    data = json.loads(json.dumps(timeseries_to_json(_small_series())))
    assert data["station"]["id"] == "0-20000-0-06278"
    assert data["parameters"]["qg"]["unit"] == "W/m²"
    assert data["data"] == [
        {"time": "2026-12-03T06:00:00Z", "qg": 0.0, "ss": None},
        {"time": "2026-12-03T06:10:00Z", "qg": 12.5, "ss": 3.0},
    ]


# --- CLI ----------------------------------------------------------------------


@pytest.fixture
def fake_cli(monkeypatch: pytest.MonkeyPatch) -> FakeEdr:
    fake = FakeEdr()

    def make_client(api_key: str) -> EdrClient:
        return EdrClient(api_key, transport=httpx.MockTransport(fake.handler))

    monkeypatch.setattr(edr_cli, "EdrClient", make_client)
    monkeypatch.delenv("KNMI_EDR_API_KEY", raising=False)
    return fake


async def test_cli_series_csv_to_stdout(fake_cli: FakeEdr) -> None:
    out = io.StringIO()
    code = await edr_cli.run(
        [
            "--api-key",
            "k",
            "series",
            "--station",
            "Heino",
            "-p",
            "qg,ss",
            "--start",
            "2026-12-03T06:00",
            "--end",
            "2026-12-03T07:00+01:00",
        ],
        out,
    )
    assert code == 0
    lines = out.getvalue().splitlines()
    assert lines[0] == "time,station_id,station_name,qg,ss"
    assert lines[1].startswith("2026-12-03T06:00:00Z,0-20000-0-06278,Heino,")
    request = next(r for r in fake_cli.requests if "/locations/" in r.url.path)
    # +01:00 is converted to UTC.
    assert request.url.params["datetime"] == "2026-12-03T06:00:00Z/2026-12-03T06:00:00Z"


async def test_cli_series_json_file_from_env_key(
    fake_cli: FakeEdr, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNMI_EDR_API_KEY", "env-key")
    target = tmp_path / "sub" / "heino.json"
    code = await edr_cli.run(
        [
            "series",
            "--station",
            "278",
            "-p",
            "qg",
            "-s",
            "2026-12-03",
            "-e",
            "2026-12-04",
            "-o",
            str(target),
        ]
    )
    assert code == 0
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["station"]["name"] == "Heino"
    assert len(data["data"]) == 2
    assert fake_cli.requests[0].headers["Authorization"] == "env-key"


async def test_cli_lists_and_searches(fake_cli: FakeEdr) -> None:
    out = io.StringIO()
    assert (
        await edr_cli.run(["--api-key", "k", "stations", "--search", "278"], out) == 0
    )
    assert out.getvalue() == "0-20000-0-06278\t278\tHeino\t52.4344\t6.2589\n"

    out = io.StringIO()
    assert (
        await edr_cli.run(["--api-key", "k", "parameters", "--search", "sunshine"], out)
        == 0
    )
    assert out.getvalue().startswith("ss\tmin\tSunshine Duration")

    out = io.StringIO()
    assert await edr_cli.run(["--api-key", "k", "collections"], out) == 0
    assert out.getvalue().startswith(f"{COLLECTION}\t")


async def test_cli_errors(
    fake_cli: FakeEdr, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await edr_cli.run(["stations"]) == 2
    assert "KNMI_EDR_API_KEY" in capsys.readouterr().err

    code = await edr_cli.run(
        ["--api-key", "k", "series", "--station", "Airport", "-p", "qg"]
    )
    assert code == 1
    assert "ambiguous" in capsys.readouterr().err


# --- Open Data API file name filter ---------------------------------------------


def test_filename_stamp_is_utc() -> None:
    aware = datetime(2024, 1, 1, 1, 30, tzinfo=UTC)
    assert _filename_stamp(aware) == "202401010130"
    cet = datetime.fromisoformat("2024-01-01T01:30:00+01:00")
    assert _filename_stamp(cet) == "202401010030"


async def test_cli_warns_when_period_has_no_data(
    fake_cli: FakeEdr, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_cli.status_for_series = 404
    out = io.StringIO()
    code = await edr_cli.run(
        ["--api-key", "k", "series", "--station", "Heino", "-p", "qg"], out
    )
    assert code == 0
    assert out.getvalue() == "time,station_id,station_name,qg\n"
    assert "data available up to 2026-12-03T16:20:00Z" in capsys.readouterr().err
