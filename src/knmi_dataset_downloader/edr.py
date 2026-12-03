"""Station time series from the KNMI Data Platform EDR API.

The EDR (Environmental Data Retrieval) API returns observations per station as
CoverageJSON, so a single parameter for a single station does not require
downloading and parsing NetCDF files. It needs its own API key: an Open Data
API key is rejected with HTTP 403 (and the other way around).
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Self, cast

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from types import TracebackType
    from typing import TextIO

EDR_BASE_URL: Final[str] = "https://api.dataplatform.knmi.nl/edr/v1"
DEFAULT_EDR_COLLECTION: Final[str] = "10-minute-in-situ-meteorological-observations"
EDR_API_KEY_ENV: Final[str] = "KNMI_EDR_API_KEY"

# The API rejects requests with more than 300,000 data points
# (time points x parameters x stations); stay well below that.
MAX_DATAPOINTS_PER_REQUEST: Final[int] = 250_000

# Used when a collection does not advertise its time step; the smallest step of
# the KNMI station collections, so chunks never get too large.
_FALLBACK_STEP: Final[timedelta] = timedelta(minutes=10)

_DURATION_RE: Final = re.compile(
    r"^P(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)

type JsonObject = dict[str, object]


class EdrError(Exception):
    """Raised when the EDR API returns an error or an unexpected response."""


class AmbiguousMatchError(EdrError):
    """Raised when a station or parameter query matches more than one item."""


class NotFoundError(EdrError):
    """Raised when a station or parameter query matches nothing."""


@dataclass(frozen=True, slots=True)
class Collection:
    """An EDR collection, e.g. ``10-minute-in-situ-meteorological-observations``."""

    id: str
    title: str
    description: str
    data_queries: tuple[str, ...]
    start: datetime | None
    end: datetime | None
    step: timedelta | None


@dataclass(frozen=True, slots=True)
class Parameter:
    """A parameter that a collection offers, e.g. ``qg`` (W/m²)."""

    name: str
    label: str
    description: str
    unit: str


@dataclass(frozen=True, slots=True)
class Station:
    """A measuring location. ``id`` is the WIGOS id, e.g. ``0-20000-0-06278``."""

    id: str
    name: str
    wmo_id: str | None
    latitude: float
    longitude: float
    type: str | None = None

    @property
    def number(self) -> int | None:
        """KNMI station number, e.g. ``278`` for Heino (WMO id ``06278``).

        Dutch WMO ids are ``06`` + the three-digit KNMI number; other stations
        (e.g. the Caribbean ``78990``) have no KNMI number.
        """
        wmo = self.wmo_id
        if (
            wmo is None
            or len(wmo) != 5
            or not wmo.isdigit()
            or not wmo.startswith("06")
        ):
            return None
        return int(wmo[2:])


@dataclass(slots=True)
class TimeSeries:
    """Observations of one station.

    ``times`` are timezone-aware UTC datetimes. For the 10-minute collection a
    time stamp is the *end* of its 10-minute interval. ``values`` maps each
    parameter name to a list aligned with ``times``; missing values are None.
    """

    collection: str
    station: Station
    parameters: list[Parameter]
    times: list[datetime] = field(default_factory=list[datetime])
    values: dict[str, list[float | None]] = field(
        default_factory=dict[str, list[float | None]]
    )

    def rows(self) -> list[dict[str, object]]:
        """One dict per time stamp: ``{"time": datetime, "<param>": value, ...}``."""
        names = [p.name for p in self.parameters]
        return [
            {"time": t, **{n: self.values[n][i] for n in names}}
            for i, t in enumerate(self.times)
        ]


def format_datetime(value: datetime) -> str:
    """Format as UTC ``YYYY-MM-DDTHH:MM:SSZ``; naive datetimes are taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_datetime(value: str) -> datetime:
    """Parse an ISO 8601 time stamp from the API into an aware UTC datetime."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_duration(value: str) -> timedelta | None:
    """Parse an ISO 8601 duration such as ``PT10M`` or ``P1D``.

    Months and years count as 28 and 365 days: the shortest possible length,
    so that request chunks based on it never hold more points than estimated.
    """
    match = _DURATION_RE.match(value)
    if match is None or not any(match.groups()):
        return None
    parts = {k: int(v) for k, v in match.groupdict().items() if v is not None}
    return timedelta(
        days=parts.get("years", 0) * 365
        + parts.get("months", 0) * 28
        + parts.get("days", 0),
        hours=parts.get("hours", 0),
        minutes=parts.get("minutes", 0),
        seconds=parts.get("seconds", 0),
    )


# --- JSON helpers (the API returns untyped JSON) -----------------------------


def _obj(value: object) -> JsonObject:
    return cast(JsonObject, value) if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return cast(list[object], value) if isinstance(value, list) else []


def _str(value: object) -> str:
    """Return a string; CoverageJSON labels may be ``{"en": "..."}``."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        labels = cast(JsonObject, value)
        text = labels.get("en", next(iter(labels.values()), ""))
        return text if isinstance(text, str) else ""
    return ""


def _float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


# --- Parsing ------------------------------------------------------------------


def parse_collection(data: JsonObject) -> Collection:
    """Parse one entry of ``GET /collections`` (or ``GET /collections/{id}``)."""
    temporal = _obj(_obj(data.get("extent")).get("temporal"))
    start: datetime | None = None
    end: datetime | None = None
    intervals = _list(temporal.get("interval"))
    if intervals:
        first = _list(intervals[0])
        if len(first) == 2 and isinstance(first[0], str) and isinstance(first[1], str):
            start, end = parse_datetime(first[0]), parse_datetime(first[1])
    step: timedelta | None = None
    for value in _list(temporal.get("values")):
        # e.g. "R784899/2012-01-01T00:00:00Z/PT10M"
        if isinstance(value, str) and value.startswith("R") and value.count("/") == 2:
            step = parse_duration(value.rsplit("/", 1)[1])
            break
    return Collection(
        id=_str(data.get("id")),
        title=_str(data.get("title")),
        description=_str(data.get("description")),
        data_queries=tuple(_obj(data.get("data_queries")).keys()),
        start=start,
        end=end,
        step=step,
    )


def parse_parameters(data: JsonObject) -> list[Parameter]:
    """Parse ``parameter_names`` of ``GET /collections/{id}``."""
    params: list[Parameter] = []
    for name, raw in _obj(data.get("parameter_names")).items():
        info = _obj(raw)
        unit = _obj(info.get("unit"))
        symbol: object = unit.get("symbol")
        # symbol is either "W/m²" or {"value": "W/m²", "type": "<qudt uri>"}
        unit_text = _str(_obj(symbol).get("value")) or _str(symbol)
        params.append(
            Parameter(
                name=name,
                label=_str(info.get("label")),
                description=_str(info.get("description")),
                unit=unit_text or _str(unit.get("label")),
            )
        )
    return sorted(params, key=lambda p: p.name.lower())


def parse_stations(data: JsonObject) -> list[Station]:
    """Parse the GeoJSON ``FeatureCollection`` of ``GET .../locations``."""
    stations: list[Station] = []
    for raw in _list(data.get("features")):
        feature = _obj(raw)
        props = _obj(feature.get("properties"))
        coords = _list(_obj(feature.get("geometry")).get("coordinates"))
        lon = _float(coords[0]) if len(coords) > 0 else None
        lat = _float(coords[1]) if len(coords) > 1 else None
        wmo_id = props.get("wmoId")
        station_type = props.get("type")
        stations.append(
            Station(
                id=_str(feature.get("id")),
                name=_str(props.get("name")),
                wmo_id=wmo_id if isinstance(wmo_id, str) else None,
                latitude=lat if lat is not None else float("nan"),
                longitude=lon if lon is not None else float("nan"),
                type=station_type if isinstance(station_type, str) else None,
            )
        )
    return stations


def parse_coverage(
    data: JsonObject, parameters: Sequence[str]
) -> dict[datetime, dict[str, float | None]]:
    """Parse a CoverageJSON (``Coverage`` or ``CoverageCollection``) response.

    Returns ``{time: {param: value}}``. Parameters missing from the response
    get None.
    """
    coverages = (
        _list(data.get("coverages"))
        if data.get("type") == "CoverageCollection"
        else [data]
    )
    result: dict[datetime, dict[str, float | None]] = {}
    for raw in coverages:
        coverage = _obj(raw)
        axes = _obj(_obj(coverage.get("domain")).get("axes"))
        times = [
            parse_datetime(t)
            for t in _list(_obj(axes.get("t")).get("values"))
            if isinstance(t, str)
        ]
        ranges = _obj(coverage.get("ranges"))
        for name in parameters:
            values = _list(_obj(ranges.get(name)).get("values"))
            for i, t in enumerate(times):
                row = result.setdefault(t, dict.fromkeys(parameters))
                if i < len(values) and (value := _float(values[i])) is not None:
                    row[name] = value
    return result


# --- Matching -----------------------------------------------------------------


def match_station(stations: Iterable[Station], query: str) -> Station:
    """Find a station by WIGOS id, KNMI station number or (part of its) name.

    ``"0-20000-0-06278"``, ``"278"``, ``"06278"`` and ``"heino"`` all find Heino.
    Raises NotFoundError or AmbiguousMatchError.
    """
    candidates = list(stations)
    q = query.strip()
    if not q:
        raise NotFoundError("Empty station query")

    exact_id = [s for s in candidates if s.id == q]
    if exact_id:
        return exact_id[0]
    if q.isdigit():
        # "278" (KNMI number) or "06278" (WMO id); both find Heino.
        by_number = [
            s
            for s in candidates
            if s.wmo_id == q or (len(q) <= 3 and s.number == int(q))
        ]
        return _single(by_number, query, "station", _station_label)

    lowered = q.casefold()
    by_name = [s for s in candidates if s.name.casefold() == lowered]
    if not by_name:
        by_name = [s for s in candidates if lowered in s.name.casefold()]
    return _single(by_name, query, "station", _station_label)


def search_stations(stations: Iterable[Station], query: str) -> list[Station]:
    """Stations whose name, WIGOS id or station number contains *query*."""
    q = query.strip().casefold()
    return [
        s
        for s in stations
        if q in s.name.casefold()
        or q in s.id
        or (s.wmo_id is not None and q in s.wmo_id)
    ]


def match_parameter(parameters: Iterable[Parameter], query: str) -> Parameter:
    """Find a parameter by exact name, or by name ignoring case if that is unique.

    Raises NotFoundError (with suggestions from labels/descriptions) or
    AmbiguousMatchError.
    """
    candidates = list(parameters)
    q = query.strip()
    exact = [p for p in candidates if p.name == q]
    if exact:
        return exact[0]
    folded = [p for p in candidates if p.name.casefold() == q.casefold()]
    if folded:
        return _single(folded, query, "parameter", _parameter_label)
    suggestions = search_parameters(candidates, q)
    hint = ""
    if suggestions:
        hint = " Did you mean: " + ", ".join(
            _parameter_label(p) for p in suggestions[:10]
        )
    raise NotFoundError(f"No parameter named {query!r}.{hint}")


def search_parameters(parameters: Iterable[Parameter], query: str) -> list[Parameter]:
    """Parameters whose name, label or description contains *query*."""
    q = query.strip().casefold()
    return [
        p
        for p in parameters
        if q in p.name.casefold()
        or q in p.label.casefold()
        or q in p.description.casefold()
    ]


def _station_label(station: Station) -> str:
    return f"{station.name} ({station.id})"


def _parameter_label(parameter: Parameter) -> str:
    return f"{parameter.name} ({parameter.label})"


def _single[T](
    matches: list[T], query: str, kind: str, describe: Callable[[T], str]
) -> T:
    if not matches:
        raise NotFoundError(f"No {kind} matches {query!r}")
    if len(matches) > 1:
        names = ", ".join(describe(m) for m in matches)
        raise AmbiguousMatchError(
            f"{kind.capitalize()} {query!r} is ambiguous: {names}"
        )
    return matches[0]


# --- Request chunking ---------------------------------------------------------


def split_time_range(
    start: datetime,
    end: datetime,
    step: timedelta,
    parameter_count: int,
    max_datapoints: int = MAX_DATAPOINTS_PER_REQUEST,
) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end]`` into chunks that stay below *max_datapoints*.

    Both ends of a chunk are inclusive in the API, so consecutive chunks share
    a boundary; duplicates are merged when the results are combined.
    """
    if end < start:
        raise ValueError("end must not be before start")
    points_per_chunk = max(1, max_datapoints // max(1, parameter_count) - 1)
    span = step * points_per_chunk
    chunks: list[tuple[datetime, datetime]] = []
    current = start
    while True:
        chunk_end = min(current + span, end)
        chunks.append((current, chunk_end))
        if chunk_end >= end:
            return chunks
        current = chunk_end


# --- Client -------------------------------------------------------------------


class EdrClient:
    """Async client for the KNMI EDR API.

    Use as ``async with EdrClient(api_key) as client: ...``.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = EDR_BASE_URL,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client: httpx.AsyncClient = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": api_key},
            timeout=timeout,
            transport=transport,
        )
        self._collections: dict[str, JsonObject] = {}
        self._stations: dict[str, list[Station]] = {}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def _get(
        self, path: str, params: Mapping[str, str] | None = None
    ) -> JsonObject:
        response = await self._client.get(path, params=params)
        if response.status_code == 403:
            raise EdrError(
                "Access denied by the KNMI EDR API (HTTP 403). The EDR API needs "
                "its own API key; an Open Data API key does not work here."
            )
        if response.status_code == 401:
            raise EdrError("The KNMI EDR API rejected the API key (HTTP 401).")
        if response.is_error:
            detail = _error_detail(response)
            if response.status_code == 404 and "no data" in detail.lower():
                raise _NoDataError(detail)
            raise EdrError(
                f"KNMI EDR API error (HTTP {response.status_code}) for {path}: {detail}"
            )
        try:
            return _obj(response.json())
        except ValueError as err:
            raise EdrError(f"KNMI EDR API returned invalid JSON for {path}") from err

    async def list_collections(self) -> list[Collection]:
        """All collections (10-minute, hourly, daily, ... observations and grids)."""
        data = await self._get("/collections")
        return [parse_collection(_obj(c)) for c in _list(data.get("collections"))]

    async def _collection_data(self, collection: str) -> JsonObject:
        if collection not in self._collections:
            self._collections[collection] = await self._get(
                f"/collections/{collection}"
            )
        return self._collections[collection]

    async def get_collection(
        self, collection: str = DEFAULT_EDR_COLLECTION
    ) -> Collection:
        """Metadata of one collection, including its time extent and step."""
        return parse_collection(await self._collection_data(collection))

    async def list_parameters(
        self, collection: str = DEFAULT_EDR_COLLECTION
    ) -> list[Parameter]:
        """Parameters of a collection, sorted by name."""
        return parse_parameters(await self._collection_data(collection))

    async def list_stations(
        self, collection: str = DEFAULT_EDR_COLLECTION
    ) -> list[Station]:
        """Stations (locations) of a collection."""
        if collection not in self._stations:
            data = await self._get(f"/collections/{collection}/locations")
            self._stations[collection] = parse_stations(data)
        return self._stations[collection]

    async def find_station(
        self, query: str, collection: str = DEFAULT_EDR_COLLECTION
    ) -> Station:
        """Find a station by WIGOS id, KNMI number (``278``) or name (``Heino``)."""
        return match_station(await self.list_stations(collection), query)

    async def find_parameter(
        self, query: str, collection: str = DEFAULT_EDR_COLLECTION
    ) -> Parameter:
        """Find a parameter by name (``qg``; case-insensitive if unique)."""
        return match_parameter(await self.list_parameters(collection), query)

    async def get_timeseries(
        self,
        station: Station | str,
        parameters: Sequence[Parameter | str],
        start: datetime,
        end: datetime,
        collection: str = DEFAULT_EDR_COLLECTION,
    ) -> TimeSeries:
        """Observations of one station for ``[start, end]`` (both inclusive).

        *station* is a Station or a query for :meth:`find_station`; parameters
        are Parameter objects or names. Naive datetimes are taken as UTC. Long
        ranges are fetched in several requests to stay below the API limit.
        """
        if not parameters:
            raise ValueError("At least one parameter is required")
        if isinstance(station, str):
            station = await self.find_station(station, collection)
        resolved = [
            p if isinstance(p, Parameter) else await self.find_parameter(p, collection)
            for p in parameters
        ]
        names = list(dict.fromkeys(p.name for p in resolved))
        resolved = [next(p for p in resolved if p.name == n) for n in names]

        info = await self.get_collection(collection)
        step = info.step or _FALLBACK_STEP
        merged: dict[datetime, dict[str, float | None]] = {}
        for chunk_start, chunk_end in split_time_range(
            _as_utc(start), _as_utc(end), step, len(names)
        ):
            chunk = await self._fetch_chunk(
                collection, station.id, names, chunk_start, chunk_end
            )
            merged.update(chunk)

        times = sorted(merged)
        return TimeSeries(
            collection=collection,
            station=station,
            parameters=resolved,
            times=times,
            values={n: [merged[t][n] for t in times] for n in names},
        )

    async def _fetch_chunk(
        self,
        collection: str,
        location_id: str,
        names: Sequence[str],
        start: datetime,
        end: datetime,
    ) -> dict[datetime, dict[str, float | None]]:
        datetime_range = f"{format_datetime(start)}/{format_datetime(end)}"
        try:
            data = await self._get(
                f"/collections/{collection}/locations/{location_id}",
                params={"parameter-name": ",".join(names), "datetime": datetime_range},
            )
        except _NoDataError:
            return {}
        return parse_coverage(data, names)


class _NoDataError(EdrError):
    """HTTP 404 'no data' for a query; an empty period, not a failure."""


def _error_detail(response: httpx.Response) -> str:
    try:
        detail = _obj(response.json()).get("detail")
    except ValueError:
        detail = None
    text = detail if isinstance(detail, str) else response.text
    return text[:500]


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def fetch_timeseries(
    api_key: str,
    station: str,
    parameters: Sequence[str],
    start: datetime,
    end: datetime,
    collection: str = DEFAULT_EDR_COLLECTION,
) -> TimeSeries:
    """Fetch a station time series in one call.

    Example: ``await fetch_timeseries(key, "Heino", ["qg"], start, end)``.
    """
    async with EdrClient(api_key) as client:
        return await client.get_timeseries(station, parameters, start, end, collection)


# --- Output -------------------------------------------------------------------


def write_csv(series: TimeSeries, out: TextIO) -> None:
    """Write ``time,station_id,station_name,<param>...``; missing values stay empty."""
    names = [p.name for p in series.parameters]
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["time", "station_id", "station_name", *names])
    for i, t in enumerate(series.times):
        writer.writerow(
            [
                format_datetime(t),
                series.station.id,
                series.station.name,
                *("" if (v := series.values[n][i]) is None else str(v) for n in names),
            ]
        )


def timeseries_to_json(series: TimeSeries) -> JsonObject:
    """A JSON-serialisable dict with station, parameter metadata and records."""
    station = series.station
    return {
        "collection": series.collection,
        "station": {
            "id": station.id,
            "name": station.name,
            "wmo_id": station.wmo_id,
            "latitude": station.latitude,
            "longitude": station.longitude,
        },
        "parameters": {
            p.name: {"label": p.label, "description": p.description, "unit": p.unit}
            for p in series.parameters
        },
        "data": [
            {
                "time": format_datetime(t),
                **{p.name: series.values[p.name][i] for p in series.parameters},
            }
            for i, t in enumerate(series.times)
        ],
    }


def write_json(series: TimeSeries, out: TextIO) -> None:
    """Write the series as JSON (see :func:`timeseries_to_json`)."""
    json.dump(timeseries_to_json(series), out, indent=2, ensure_ascii=False)
    _ = out.write("\n")
