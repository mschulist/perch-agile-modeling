"""Reading CSV, TSV and Parquet tables."""

from pathlib import Path

import polars as pl
from polars.exceptions import PolarsError

from agile_review.errors import SetupError

# "None" is left out on purpose: it is a real category in some covariates.
MISSING_VALUES = ["", "NA", "N/A", "NaN", "nan", "null", "NULL"]

_DATETIME_FORMATS = [
    "%Y-%m-%d %H:%M:%S%.f",
    "%Y-%m-%dT%H:%M:%S%.f",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y:%m:%d %H:%M:%S",  # EXIF
    "%Y%m%d_%H%M%S",
]
_DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"]


def scan_table(path: Path) -> pl.LazyFrame:
    """Open a table lazily. A folder is read as a set of Parquet files.

    CSV values stay text, so that IDs such as "007" are not changed.
    """
    if not path.exists():
        raise SetupError(f"File not found: {path}")
    try:
        if path.is_dir():
            return pl.scan_parquet(path / "*.parquet")
        suffix = path.suffix.lower()
        if suffix in {".parquet", ".pq"}:
            return pl.scan_parquet(path)
        if suffix in {".csv", ".tsv"}:
            separator = "\t" if suffix == ".tsv" else ","
            return pl.scan_csv(path, infer_schema=False, separator=separator)
    except (PolarsError, OSError) as error:
        raise SetupError(f"Could not read {path}: {error}") from None
    raise SetupError(f"Unsupported file type: {path} (use .csv, .tsv or .parquet)")


def table_columns(path: Path) -> list[str]:
    try:
        return scan_table(path).collect_schema().names()
    except (PolarsError, OSError) as error:
        raise SetupError(f"Could not read {path}: {error}") from None


def require_columns(path: Path, columns: list[str | None]) -> dict[str, pl.DataType]:
    """Check that `columns` exist, and return the table's column types."""
    names = table_columns(path)
    missing = [name for name in columns if name is not None and name not in names]
    if missing:
        raise SetupError(
            f"{path} has no column {', '.join(map(repr, missing))}. "
            f"It has: {', '.join(names)}"
        )
    return dict(scan_table(path).collect_schema())


def text(column: str) -> pl.Expr:
    """The column as trimmed text, with empty text as null."""
    value = pl.col(column).cast(pl.String).str.strip_chars()
    return pl.when(value != "").then(value)


def number(column: str, dtype: pl.DataType) -> pl.Expr:
    """The column as a float. Anything unreadable or not finite is null."""
    value = pl.col(column)
    if dtype == pl.String:
        value = value.str.strip_chars()
    value = value.cast(pl.Float64, strict=False)
    return pl.when(value.is_finite()).then(value)


def moment(column: str, dtype: pl.DataType, fmt: str | None) -> pl.Expr:
    """The column as a local date and time, exactly as written.

    UTC offsets are dropped rather than applied, so that a camera-day stays the
    day shown on the camera.
    """
    if isinstance(dtype, pl.Datetime):
        return pl.col(column).dt.replace_time_zone(None).cast(pl.Datetime("us"))
    if dtype == pl.Date:
        return pl.col(column).cast(pl.Datetime("us"))
    value = text(column)
    if fmt is not None:
        has_time = any(code in fmt for code in ("%H", "%I", "%T", "%R"))
        if has_time:
            return value.str.to_datetime(fmt, strict=False, time_unit="us")
        return value.str.to_date(fmt, strict=False).cast(pl.Datetime("us"))
    value = value.str.replace(
        r"(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*(?:Z|[+-]\d{2}:?\d{2})$", "${1}"
    )
    return pl.coalesce(
        *(
            value.str.to_datetime(f, strict=False, time_unit="us")
            for f in _DATETIME_FORMATS
        ),
        *(
            value.str.to_date(f, strict=False).cast(pl.Datetime("us"))
            for f in _DATE_FORMATS
        ),
    )
