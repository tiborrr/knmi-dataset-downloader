"""``knmi-edr``: station time series from the KNMI EDR API."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx

from .edr import (
    DEFAULT_EDR_COLLECTION,
    EDR_API_KEY_ENV,
    EdrClient,
    EdrError,
    format_datetime,
    search_parameters,
    search_stations,
    write_csv,
    write_json,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import TextIO

DEFAULT_SERIES_WINDOW = timedelta(days=1)


def parse_datetime_arg(value: str) -> datetime:
    """Parse ISO 8601 (``2024-01-01`` or ``2024-01-01T06:00``); naive means UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError(
            f"Invalid date {value!r}: use ISO 8601, e.g. 2024-01-01T06:00:00"
        ) from err
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def build_parser() -> argparse.ArgumentParser:
    """Argument parser for ``knmi-edr``."""
    parser = argparse.ArgumentParser(
        prog="knmi-edr",
        description=(
            "Fetch KNMI station observations from the EDR API. Needs an EDR API "
            f"key via --api-key or the {EDR_API_KEY_ENV} environment variable."
        ),
    )
    _ = parser.add_argument(
        "--api-key",
        help=f"KNMI EDR API key (default: ${EDR_API_KEY_ENV})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    _ = sub.add_parser("collections", help="List the available collections")

    def add_collection(p: argparse.ArgumentParser) -> None:
        _ = p.add_argument(
            "-C",
            "--collection",
            default=DEFAULT_EDR_COLLECTION,
            help=f"EDR collection (default: {DEFAULT_EDR_COLLECTION})",
        )

    params = sub.add_parser("parameters", help="List or search parameters")
    add_collection(params)
    _ = params.add_argument(
        "--search", help="Only parameters whose name, label or description match"
    )

    stations = sub.add_parser("stations", help="List or search stations")
    add_collection(stations)
    _ = stations.add_argument(
        "--search", help="Only stations whose name, WIGOS id or number match"
    )

    series = sub.add_parser(
        "series", help="Fetch a time series for one station and write CSV or JSON"
    )
    add_collection(series)
    _ = series.add_argument(
        "--station",
        required=True,
        help="Station name (Heino), KNMI number (278) or WIGOS id (0-20000-0-06278)",
    )
    _ = series.add_argument(
        "-p",
        "--parameter",
        action="append",
        required=True,
        help="Parameter name, e.g. qg; repeat or comma-separate for more",
    )
    _ = series.add_argument(
        "-s",
        "--start",
        type=parse_datetime_arg,
        help="Start (ISO 8601, UTC if no offset; default: 24 hours before --end)",
    )
    _ = series.add_argument(
        "-e",
        "--end",
        type=parse_datetime_arg,
        help="End (ISO 8601, UTC if no offset; default: now)",
    )
    _ = series.add_argument(
        "-f",
        "--format",
        choices=["csv", "json"],
        help="Output format (default: from the -o extension, else csv)",
    )
    _ = series.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Output file (default: stdout)",
    )
    return parser


def _split_parameters(values: Sequence[str]) -> list[str]:
    return [p.strip() for v in values for p in v.split(",") if p.strip()]


async def run(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    """Run the CLI; returns the process exit code."""
    stream: TextIO = out or sys.stdout
    args = build_parser().parse_args(argv)
    api_key = cast(str | None, args.api_key) or os.environ.get(EDR_API_KEY_ENV)
    if not api_key:
        print(
            f"No EDR API key: pass --api-key or set {EDR_API_KEY_ENV}. Request a "
            "key at https://developer.dataplatform.knmi.nl/edr-api (an Open Data "
            "API key does not work for EDR).",
            file=sys.stderr,
        )
        return 2

    try:
        async with EdrClient(api_key) as client:
            return await _dispatch(client, args, stream)
    except (EdrError, httpx.HTTPError, ValueError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


async def _dispatch(client: EdrClient, args: argparse.Namespace, out: TextIO) -> int:
    command = cast(str, args.command)
    if command == "collections":
        for c in await client.list_collections():
            queries = ",".join(c.data_queries)
            print(f"{c.id}\t{c.title}\t[{queries}]", file=out)
        return 0

    collection = cast(str, args.collection)
    if command == "parameters":
        found = await client.list_parameters(collection)
        if search := cast(str | None, args.search):
            found = search_parameters(found, search)
        for p in found:
            print(f"{p.name}\t{p.unit}\t{p.label}\t{p.description}", file=out)
        return 0

    if command == "stations":
        stations = await client.list_stations(collection)
        if search := cast(str | None, args.search):
            stations = search_stations(stations, search)
        for s in stations:
            number = "" if s.number is None else str(s.number)
            print(f"{s.id}\t{number}\t{s.name}\t{s.latitude}\t{s.longitude}", file=out)
        return 0

    return await _series(client, args, collection, out)


async def _series(
    client: EdrClient, args: argparse.Namespace, collection: str, out: TextIO
) -> int:
    end = cast(datetime | None, args.end) or datetime.now(UTC)
    start = cast(datetime | None, args.start) or end - DEFAULT_SERIES_WINDOW
    output = cast(Path | None, args.output)
    fmt = cast(str | None, args.format) or (
        "json" if output is not None and output.suffix.lower() == ".json" else "csv"
    )

    station = await client.find_station(cast(str, args.station), collection)
    parameters = [
        await client.find_parameter(name, collection)
        for name in _split_parameters(cast(list[str], args.parameter))
    ]
    series = await client.get_timeseries(station, parameters, start, end, collection)
    if not series.times:
        latest = (await client.get_collection(collection)).end
        hint = f" (data available up to {format_datetime(latest)})" if latest else ""
        print(f"Warning: no data in this period{hint}", file=sys.stderr)
    writer = write_json if fmt == "json" else write_csv

    if output is None:
        writer(series, out)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8", newline="") as fh:
            writer(series, fh)
        print(
            f"Wrote {len(series.times)} rows for {station.name} ({station.id}), "
            f"{format_datetime(start)} - {format_datetime(end)}, to {output}",
            file=sys.stderr,
        )
    return 0


def main() -> None:
    """Entry point for ``knmi-edr``."""
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()
