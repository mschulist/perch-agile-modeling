"""Turning site table columns into standardized occupancy covariates."""

from typing import Any

import polars as pl

from agile_review.errors import SetupError
from agile_review.ingest.tables import MISSING_VALUES

MAX_LEVELS = 20


def clean_covariates(sites: pl.DataFrame, columns: list[str]) -> pl.DataFrame:
    """Convert each column to numbers if possible, otherwise to text."""
    cleaned = []
    for name in columns:
        column = sites[name]
        if column.dtype == pl.Boolean or column.dtype.is_numeric():
            values = column.cast(pl.Float64)
            cleaned.append(
                pl.select(pl.when(values.is_finite()).then(values).alias(name))[name]
            )
            continue
        if column.dtype.is_temporal() or column.dtype.is_nested():
            raise SetupError(
                f"Site column {name!r} has type {column.dtype}, which can't be a "
                "covariate. Add it to sites.exclude_columns."
            )
        values = column.cast(pl.String).str.strip_chars()
        values = values.set(values.is_in(MISSING_VALUES), None)
        numbers = values.cast(pl.Float64, strict=False)
        if numbers.null_count() == values.null_count():
            values = numbers
        cleaned.append(values.alias(name))
    return sites.with_columns(cleaned)


def encode_covariates(
    sites: pl.DataFrame, columns: list[str]
) -> tuple[pl.DataFrame, list[dict[str, Any]], list[str]]:
    """Standardize numeric columns and split text columns into 0/1 columns.

    Returns the encoded columns, how each was encoded, and the columns that were
    dropped because every site has the same value.
    """
    encoded: list[pl.Series] = []
    encoding: list[dict[str, Any]] = []
    constant: list[str] = []
    for name in columns:
        values = sites[name]
        if values.n_unique() < 2:
            constant.append(name)
            continue
        if values.dtype == pl.Float64:
            mean = float(values.mean())  # type: ignore[arg-type]
            sd = float(values.std(ddof=0))  # type: ignore[arg-type]
            encoded.append(((values - mean) / sd).alias(name))
            encoding.append(
                {"name": name, "column": name, "kind": "number", "mean": mean, "sd": sd}
            )
            continue
        levels = sorted(values.unique().to_list())
        if len(levels) > MAX_LEVELS:
            raise SetupError(
                f"Site column {name!r} is text with {len(levels)} different values, so "
                "it looks like an ID or a note. Add it to sites.exclude_columns."
            )
        reference, *others = levels
        for level in others:
            label = f"{name}={level}"
            encoded.append((values == level).cast(pl.Float64).alias(label))
            encoding.append(
                {
                    "name": label,
                    "column": name,
                    "kind": "category",
                    "level": level,
                    "reference": reference,
                }
            )
    names = [series.name for series in encoded]
    if len(set(names)) != len(names):
        raise SetupError("Two site covariates end up with the same name.")
    return pl.DataFrame(encoded), encoding, constant
