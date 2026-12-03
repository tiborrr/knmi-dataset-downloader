from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

DEFAULT_OUTPUT_DIR: Final = Path("./datasets")
# Successor of "Actuele10mindataKNMIstations" v2, which stopped receiving files
# on 2025-10-02.
DEFAULT_DATASET_NAME: Final[str] = "10-minute-in-situ-meteorological-observations"
DEFAULT_DATASET_VERSION: Final[str] = "1.0"
DEFAULT_MAX_CONCURRENT: Final[int] = 10
DEFAULT_TIME_WINDOW: Final[timedelta] = timedelta(hours=1, minutes=30)

# Datasets whose file names end in the observation time (``YYYYmmddHHMM.nc``).
# Their date range is matched against the file name rather than the modification
# time: the history of these datasets was uploaded in bulk, so modification
# times do not reflect the observation time.
FILENAME_TIME_PREFIXES: Final[dict[str, str]] = {
    "10-minute-in-situ-meteorological-observations": "KMDS__OPER_P___10M_OBS_L2_",
}


def get_default_date_range() -> tuple[datetime, datetime]:
    """Return the default query window as UTC, matching the KNMI API (+00:00)."""
    end = datetime.now(UTC)
    start = end - DEFAULT_TIME_WINDOW
    return start, end
