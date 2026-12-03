from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import aiofiles
import httpx
from kiota_abstractions.authentication.api_key_authentication_provider import (
    ApiKeyAuthenticationProvider,
    KeyLocation,
)
from kiota_http.httpx_request_adapter import HttpxRequestAdapter
from kiota_serialization_json.json_parse_node_factory import JsonParseNodeFactory
from kiota_serialization_json.json_serialization_writer_factory import (
    JsonSerializationWriterFactory,
)
from tqdm.asyncio import tqdm as async_tqdm

from .api_key import get_anonymous_api_key
from .defaults import (
    DEFAULT_DATASET_NAME,
    DEFAULT_DATASET_VERSION,
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_OUTPUT_DIR,
    FILENAME_TIME_PREFIXES,
    get_default_date_range,
)
from .knmi_dataset_api.api_client import ApiClient
from .knmi_dataset_api.v1.datasets.item.versions.item.files import (
    files_request_builder,
    get_order_by_query_parameter_type,
    get_sorting_query_parameter_type,
)

if TYPE_CHECKING:
    from .knmi_dataset_api.models.file_summary import FileSummary

FilesRequestBuilder = files_request_builder.FilesRequestBuilder
GetOrderByQueryParameterType = (
    get_order_by_query_parameter_type.GetOrderByQueryParameterType
)
GetSortingQueryParameterType = (
    get_sorting_query_parameter_type.GetSortingQueryParameterType
)

log = logging.getLogger(__name__)


class _SupportsTqdmUpdate(Protocol):
    """Structural type for tqdm / tqdm.asyncio instances used in ``download_file``."""

    def update(self, n: float = 1) -> bool | None: ...
    def close(self) -> None: ...


@dataclass
class DownloadStats:
    """Statistics for the download process."""

    total_files: int = 0
    skipped_files: int = 0
    downloaded_files: int = 0
    failed_files: list[str] = field(default_factory=list)
    total_bytes_downloaded: int = 0


@dataclass
class DownloadContext:
    """Context for download operations."""

    client: ApiClient
    http_client: httpx.AsyncClient
    dataset_name: str
    version: str
    output_dir: Path
    stats: DownloadStats
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))


def initialize_client(api_key: str) -> ApiClient:
    """Initialize the KNMI API client with proper authentication and serialization.

    Args:
        api_key (str): The API key for authentication

    Returns:
        ApiClient: Configured API client
    """
    auth_provider = ApiKeyAuthenticationProvider(
        api_key=api_key,
        parameter_name="Authorization",
        key_location=KeyLocation.Header,
    )

    request_adapter = HttpxRequestAdapter(
        authentication_provider=auth_provider,
        parse_node_factory=JsonParseNodeFactory(),
        serialization_writer_factory=JsonSerializationWriterFactory(),
        base_url="https://api.dataplatform.knmi.nl/open-data",
    )

    return ApiClient(request_adapter)


def format_size(size_bytes: int) -> str:
    """Format bytes into human readable string."""
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes = int(size_bytes / 1024)
    return f"{size_bytes:.1f} TB"


def _api_utc_iso(dt: datetime) -> str:
    """Format *dt* as a UTC instant with +00:00 for KNMI list-files queries."""
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _filename_stamp(dt: datetime) -> str:
    """Format *dt* as the UTC ``YYYYmmddHHMM`` stamp used in KNMI file names."""
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(UTC).strftime("%Y%m%d%H%M")


async def get_files_list(
    context: DownloadContext,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    limit: int | None = None,
) -> list[FileSummary]:
    """Get list of files for the specified date range.

    Args:
        context (DownloadContext): Download context containing client and configuration
        start_date (datetime | None): Start date for the files. Defaults to 1 day ago.
        end_date (datetime | None): End date for the files. Defaults to now.
        limit (int | None): Maximum number of files to retrieve. Defaults to None.

    Returns:
        list[FileSummary]: List of file information objects from the KNMI API
    """
    # Use default date range if not specified
    if start_date is None or end_date is None:
        default_start, default_end = get_default_date_range()
        start_date = default_start if start_date is None else start_date
        end_date = default_end if end_date is None else end_date

    prefix = FILENAME_TIME_PREFIXES.get(context.dataset_name)
    if prefix is None:
        order_by = GetOrderByQueryParameterType.LastModified
        begin = _api_utc_iso(start_date)
        end_iso = _api_utc_iso(end_date)
    else:
        # Match the observation time in the file name; "<end>.nc" keeps the
        # file at the end time itself in the (inclusive) range.
        order_by = GetOrderByQueryParameterType.Filename
        begin = f"{prefix}{_filename_stamp(start_date)}"
        end_iso = f"{prefix}{_filename_stamp(end_date)}.nc"

    config = FilesRequestBuilder.FilesRequestBuilderGetQueryParameters(
        max_keys=limit,
        order_by=order_by,
        sorting=GetSortingQueryParameterType.Desc,
        begin=begin,
        end=end_iso,
    )

    request_configuration = (
        FilesRequestBuilder.FilesRequestBuilderGetRequestConfiguration(
            query_parameters=config
        )
    )

    response = await (
        context.client.v1.datasets.by_dataset_name(dataset_name=context.dataset_name)
        .versions.by_version_id(version_id=context.version)
        .files.get(request_configuration=request_configuration)
    )

    if response is None:
        raise ValueError("No response from API")

    all_files = response.files or []

    # Handle pagination if there are more files
    while response.is_truncated:
        config.next_page_token = response.next_page_token
        response = await (
            context.client.v1.datasets.by_dataset_name(
                dataset_name=context.dataset_name
            )
            .versions.by_version_id(version_id=context.version)
            .files.get(request_configuration=request_configuration)
        )
        if response is None:
            raise ValueError("No response from API")
        all_files.extend(response.files or [])
        if limit is not None and len(all_files) >= limit:
            break

    return all_files[:limit]


async def download_file(
    context: DownloadContext,
    filename: str,
    expected_size: int,
    files_progress: _SupportsTqdmUpdate,
    bytes_progress: _SupportsTqdmUpdate,
) -> None:
    """Download a single file from the dataset.

    Args:
        context (DownloadContext): Download context containing clients and configuration
        filename (str): Name of the file to download
        expected_size (int): Expected size of the file in bytes
        files_progress: tqdm instance for per-file count (``tqdm.asyncio``).
        bytes_progress: tqdm instance for byte totals (``tqdm.asyncio``).
    """
    async with context.semaphore:  # Limit concurrent downloads
        output_path = context.output_dir / filename
        output_path.parent.mkdir(parents=True, exist_ok=True)  # Ensure directory exists

        if output_path.exists():
            context.stats.skipped_files += 1
            _ = files_progress.update(n=1)
            _ = bytes_progress.update(n=expected_size)
            return

        try:
            download_url = await (
                context.client.v1.datasets.by_dataset_name(
                    dataset_name=context.dataset_name
                )
                .versions.by_version_id(version_id=context.version)
                .files.by_filename(filename=filename)
                .url.get()
            )

            if download_url is None or download_url.temporary_download_url is None:
                raise ValueError("No download URL found")

            # Create progress bar for this file
            file_progress = async_tqdm(
                total=expected_size,
                desc=f"Downloading {filename}",
                unit="iB",
                unit_scale=True,
                leave=False,
            )

            # Stream the download with progress
            async with context.http_client.stream(
                method="GET", url=download_url.temporary_download_url
            ) as response:
                _ = response.raise_for_status()
                async with aiofiles.open(file=output_path, mode="wb") as f:
                    downloaded_size = 0
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        _ = await f.write(chunk)
                        chunk_size = len(chunk)
                        downloaded_size += chunk_size
                        _ = file_progress.update(n=chunk_size)
                        _ = bytes_progress.update(n=chunk_size)

            _ = file_progress.close()
            _ = files_progress.update(n=1)

            context.stats.downloaded_files += 1
            context.stats.total_bytes_downloaded += downloaded_size
            mb = downloaded_size / 1024 / 1024
            log.debug("Successfully downloaded: %s (%.1f MB)", filename, mb)

        except Exception as e:
            log.error("Error downloading %s: %s", filename, e)
            context.stats.failed_files.append(filename)
            if output_path.exists():
                output_path.unlink()  # Remove partially downloaded file
            raise


async def download(
    api_key: str | None = None,
    dataset_name: str = DEFAULT_DATASET_NAME,
    version: str = DEFAULT_DATASET_VERSION,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    limit: int | None = None,
) -> DownloadStats:
    """Download dataset files for the specified date range.

    Args:
        api_key (str | None): KNMI API key. If None, an anonymous API key is used.
        dataset_name (str): Name of the dataset.
        version (str): Version of the dataset.
        max_concurrent (int): Maximum number of concurrent downloads.
        output_dir (str | Path): Output directory for downloaded files.
        start_date (datetime | None): Start of file range. Default: 1h30m ago.
        end_date (datetime | None): End of file range. Default: now.
        limit (int | None): Max files to download. None means all.

    Returns:
        DownloadStats: Statistics about the download process
    """
    if not api_key:
        api_key = await get_anonymous_api_key()

    # Initialize clients and context
    client = initialize_client(api_key)
    http_client = httpx.AsyncClient()

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    context = DownloadContext(
        client=client,
        http_client=http_client,
        dataset_name=dataset_name,
        version=version,
        output_dir=output_path,
        stats=DownloadStats(),
        semaphore=asyncio.Semaphore(max_concurrent),
    )

    try:
        files = await get_files_list(
            context=context, start_date=start_date, end_date=end_date, limit=limit
        )

        total_files = len(files)
        total_size = sum(file.size or 0 for file in files)

        context.stats.total_files = total_files

        # Main progress bar for overall progress (both files and bytes)
        with (
            async_tqdm(
                total=total_files,
                desc="Total Files",
                position=0,
                leave=True,
            ) as files_progress,
            async_tqdm(
                total=total_size,
                desc="Total Bytes",
                unit="iB",
                unit_scale=True,
                position=1,
                leave=True,
            ) as bytes_progress,
        ):
            # Download files concurrently with semaphore limiting
            tasks = [
                download_file(
                    context=context,
                    filename=file.filename,
                    expected_size=file.size or 0,
                    files_progress=files_progress,
                    bytes_progress=bytes_progress,
                )
                for file in files
                if file.filename is not None
            ]
            _ = await asyncio.gather(*tasks, return_exceptions=True)

        # Print summary
        # fmt: off
        log.info("\nDownload Summary:")
        log.info("Total files found:      %s", context.stats.total_files)
        log.info("Files already present:  %s", context.stats.skipped_files)
        log.info("Files downloaded:       %s", context.stats.downloaded_files)
        log.info("Failed downloads:       %s", len(context.stats.failed_files))
        dl = format_size(context.stats.total_bytes_downloaded)
        log.info("Total data downloaded:  %s", dl)
        # fmt: on

        if context.stats.failed_files:
            log.warning("\nFailed downloads:")
            for filename in context.stats.failed_files:
                log.warning("- %s", filename)

    except Exception as e:
        log.error("Error during download process: %s", e)
        raise

    finally:
        await http_client.aclose()  # Ensure HTTP client is properly closed

    return context.stats
