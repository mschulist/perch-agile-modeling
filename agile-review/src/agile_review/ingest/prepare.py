"""Reading and checking all inputs, before anything is written."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import polars as pl
from polars.exceptions import PolarsError

from agile_review.config import Config
from agile_review.errors import SetupError
from agile_review.ingest.covariates import clean_covariates, encode_covariates
from agile_review.ingest.tables import (
    moment,
    number,
    require_columns,
    scan_table,
    text,
)

SUBSAMPLE_SEED = 0
# Keeps probabilities of exactly 0 or 1 finite.
LOGIT_EPS = 1e-6


@dataclass
class Prepared:
    """Everything setup will write, one frame per database table."""

    sites: pl.DataFrame  # id, name, then one column per covariate
    media: pl.DataFrame  # id, site_id, path, captured_at, available
    units: pl.DataFrame  # id, site_id, start_at
    species: pl.DataFrame  # id, name
    unit_scores: pl.DataFrame  # species_id, unit_id, score, media_id, t_start, t_end
    pc_visits: pl.DataFrame | None  # id, site_id, visit
    pc_counts: pl.DataFrame | None  # species_id, visit_id, count
    covariates: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)


class MissingRowsUnanswered(SetupError):
    """Point counts have missing rows and the config doesn't say what they mean."""


def _examples(values: pl.Series, limit: int = 3) -> str:
    shown = ", ".join(map(str, values.head(limit).to_list()))
    return shown + (", ..." if len(values) > limit else "")


def _with_id(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.with_row_index("id", offset=1).with_columns(
        pl.col("id").cast(pl.Int64)
    )


def _relative_file(column: str, root: Path) -> pl.Expr:
    """File names as in the media table: relative to the media folder."""
    value = text(column)
    resolved = root.resolve()
    prefixes = [root] if resolved == root else [root, resolved]
    for prefix in prefixes:
        value = value.str.strip_prefix(f"{prefix}/")
    return value.str.strip_prefix("./")


def score_range(config: Config) -> tuple[float, float]:
    """The lowest and highest score, to spot probabilities."""
    columns = config.scores.columns
    dtypes = require_columns(config.scores.path, [columns.score])
    score = number(columns.score, dtypes[columns.score])
    low, high = (
        scan_table(config.scores.path)
        .select(low=score.min(), high=score.max())
        .collect(engine="streaming")
        .row(0)
    )
    if low is None:
        raise SetupError(f"No readable scores in column {columns.score!r}.")
    return low, high


def _read_sites(config: Config, warnings: list[str]) -> tuple[pl.DataFrame, list[str]]:
    source = config.sites
    dtypes = require_columns(
        source.table, [source.site_column, *source.exclude_columns]
    )
    columns = [
        name
        for name in dtypes
        if name != source.site_column and name not in source.exclude_columns
    ]
    if not columns:
        raise SetupError("The site table has no covariate columns left to use.")
    frame = (
        scan_table(source.table)
        .select(text(source.site_column).alias("__site"), *columns)
        .filter(pl.col("__site").is_not_null())
        .collect()
    )
    duplicated = (
        frame.filter(pl.col("__site").is_duplicated())["__site"].unique().sort()
    )
    if len(duplicated):
        raise SetupError(
            f"The site table lists some sites twice: {_examples(duplicated)}"
        )
    frame = clean_covariates(frame, columns)
    incomplete = frame.filter(pl.any_horizontal(pl.col(columns).is_null()))
    if len(incomplete):
        warnings.append(
            f"{len(incomplete)} site(s) left out because a covariate is missing: "
            f"{_examples(incomplete['__site'].sort())}"
        )
    frame = frame.filter(pl.all_horizontal(pl.col(columns).is_not_null()))
    if frame.is_empty():
        raise SetupError("Every site is missing at least one covariate.")
    return frame, columns


def _read_media(config: Config, warnings: list[str]) -> pl.DataFrame:
    source = config.media
    columns = source.columns
    dtypes = require_columns(
        source.table, [columns.file, columns.site, columns.datetime]
    )
    captured_at = (
        pl.lit(None, dtype=pl.Datetime("us"))
        if columns.datetime is None
        else moment(columns.datetime, dtypes[columns.datetime], source.datetime_format)
    )
    media = (
        scan_table(source.table)
        .select(
            file=_relative_file(columns.file, source.root),
            site=text(columns.site),
            captured_at=captured_at,
        )
        .filter(pl.col("file").is_not_null())
        .collect()
    )
    if media.is_empty():
        raise SetupError("The media table lists no files.")
    duplicated = media.filter(pl.col("file").is_duplicated())["file"].unique().sort()
    if len(duplicated):
        raise SetupError(
            f"The media table lists some files twice: {_examples(duplicated)}"
        )
    if columns.datetime is not None:
        undated = media.filter(pl.col("captured_at").is_null())
        if len(undated) == len(media):
            raise SetupError(
                f"No dates in column {columns.datetime!r} could be read. Set "
                "media.datetime_format, for example '%m/%d/%Y %H:%M'."
            )
        if len(undated):
            effect = "left out" if source.kind == "image" else "kept without a date"
            warnings.append(
                f"{len(undated)} file(s) {effect} because the date is missing or "
                f"unreadable: {_examples(undated['file'].sort())}"
            )
    return media


def _build_units(config: Config, media: pl.DataFrame) -> pl.DataFrame:
    """Give every file a unit: itself for audio, its site and day for images."""
    if config.media.kind == "audio":
        media = media.with_columns(start_at=pl.col("captured_at"), key=pl.col("file"))
    else:
        media = media.filter(pl.col("captured_at").is_not_null()).with_columns(
            start_at=pl.col("captured_at").dt.truncate("1d"), key=pl.lit("")
        )
    units = (
        media.select("site", "start_at", "key")
        .unique()
        .sort("site", "start_at", "key")
        .with_row_index("unit")
    )
    limit = config.units.max_per_site
    if limit is not None:
        units = units.filter(
            pl.int_range(pl.len()).shuffle(seed=SUBSAMPLE_SEED).over("site") < limit
        )
    return media.join(
        units, on=["site", "start_at", "key"], how="inner", nulls_equal=True
    ).select("file", "site", "captured_at", "unit", "start_at")


def _top_scores(
    config: Config, all_media: pl.DataFrame, media: pl.DataFrame, warnings: list[str]
) -> pl.DataFrame:
    """The best window or image per species and unit."""
    source = config.scores
    columns = source.columns
    audio = config.media.kind == "audio"
    start, end = (columns.start_s, columns.end_s) if audio else (None, None)
    dtypes = require_columns(
        source.path, [columns.file, columns.species, columns.score, start, end]
    )
    nothing = pl.lit(None, dtype=pl.Float64)
    scores = scan_table(source.path).select(
        file=_relative_file(columns.file, config.media.root),
        species=text(columns.species),
        score=number(columns.score, dtypes[columns.score]),
        t_start=nothing if start is None else number(start, dtypes[start]),
        t_end=nothing if end is None else number(end, dtypes[end]),
    )
    if source.species is not None:
        scores = scores.filter(pl.col("species").is_in(source.species))
    required = ["file", "species", "score", *(["t_start"] if audio else [])]
    complete = pl.all_horizontal(pl.col(required).is_not_null())

    total, unusable, low, high = (
        scores.select(
            total=pl.len(),
            unusable=(~complete).sum(),
            low=pl.col("score").min(),
            high=pl.col("score").max(),
        )
        .collect(engine="streaming")
        .row(0)
    )
    if total == unusable:
        raise SetupError("The score file has no usable rows for the chosen species.")
    if unusable:
        warnings.append(
            f"{unusable:,} of {total:,} score rows skipped because a value is missing "
            "or unreadable."
        )
    if source.transform == "logit" and (low < 0 or high > 1):
        raise SetupError(
            f"scores.transform is 'logit' but scores range from {low:g} to {high:g}, "
            "so they aren't probabilities."
        )
    if source.transform == "none" and low >= 0 and high <= 1:
        warnings.append(
            "All scores are between 0 and 1. If they are probabilities, set "
            "scores.transform to 'logit'."
        )
    scores = scores.filter(complete)

    score_files = scores.select("file").unique().collect(engine="streaming")
    unknown = score_files.join(all_media, on="file", how="anti")["file"].sort()
    if len(unknown) == len(score_files):
        raise SetupError(
            "No file in the scores matches the media table.\n"
            f"  Scores: {_examples(unknown)}\n"
            f"  Media table: {_examples(all_media['file'].sort())}"
        )
    if len(unknown):
        warnings.append(
            f"{len(unknown):,} scored file(s) left out because they aren't in the "
            f"media table: {_examples(unknown)}"
        )

    # Two passes keep memory low: find each maximum, then find where it is.
    keys = ["species", "unit"]
    scores = scores.join(media.lazy().select("file", "unit"), on="file", how="inner")
    maxima = (
        scores.group_by(keys).agg(pl.col("score").max()).collect(engine="streaming")
    )
    top = (
        scores.join(maxima.lazy(), on=[*keys, "score"], how="inner")
        .collect(engine="streaming")
        # Ties go to the earliest window, so setup gives the same result each time.
        .sort(*keys, "file", "t_start")
        .unique(keys, keep="first", maintain_order=True)
    )
    if top.is_empty():
        raise SetupError(
            "No scored file belongs to a usable site. Check that site names match in "
            "the media and site tables."
        )
    if audio:
        top = top.with_columns(
            pl.col("t_end").fill_null(pl.col("t_start") + source.window_s)
        )
        if top.select((pl.col("t_end") <= pl.col("t_start")).any()).item():
            raise SetupError("Some windows end before they start.")
    if source.transform == "logit":
        clipped = pl.col("score").clip(LOGIT_EPS, 1 - LOGIT_EPS)
        top = top.with_columns(score=(clipped / (1 - clipped)).log())
    return top


def _read_point_counts(
    config: Config, sites: pl.DataFrame, species: list[str], warnings: list[str]
) -> pl.DataFrame:
    """Counts per site, visit and species. `count` is null if not surveyed."""
    source = config.point_counts
    assert source is not None
    columns = source.columns
    names = [columns.site, columns.visit, columns.species, columns.count]
    dtypes = require_columns(source.table, [*names])
    raw = (
        scan_table(source.table)
        .select(
            site=text(columns.site),
            visit=text(columns.visit),
            species=text(columns.species),
            count=number(columns.count, dtypes[columns.count]),
            written=text(columns.count),
        )
        .collect()
    )
    unreadable = raw.filter(
        pl.col("count").is_null()
        & pl.col("written").is_not_null()
        & ~pl.col("written").is_in(["NA", "N/A", "NaN", "nan", "null", "NULL"])
    )
    if len(unreadable):
        raise SetupError(
            f"Some point counts aren't numbers: {_examples(unreadable['written'])}"
        )
    if raw.select((pl.col("count") < 0).any()).item():
        raise SetupError("Some point counts are negative.")
    unnamed = pl.any_horizontal(pl.col("site", "visit", "species").is_null())
    if skipped := len(raw.filter(unnamed)):
        warnings.append(
            f"{skipped} point count row(s) skipped because the site, visit or species "
            "is missing."
        )
    raw = raw.filter(~unnamed)

    unknown_sites = raw.join(sites, left_on="site", right_on="__site", how="anti")
    if len(unknown_sites):
        names_out = unknown_sites["site"].unique().sort()
        warnings.append(
            f"Point counts from {len(names_out)} site(s) left out because the site "
            f"isn't usable: {_examples(names_out)}"
        )
    raw = raw.join(sites, left_on="site", right_on="__site", how="semi")
    if raw.is_empty():
        raise SetupError("No point count belongs to a usable site.")

    counted = set(raw["species"].unique())
    if not counted & set(species):
        raise SetupError(
            "No species name appears in both the scores and the point counts.\n"
            f"  Scores: {_examples(pl.Series(species))}\n"
            f"  Point counts: {_examples(pl.Series(sorted(counted)))}"
        )
    if only_counted := sorted(counted - set(species)):
        warnings.append(
            f"{len(only_counted)} species in the point counts have no scores and are "
            f"ignored: {_examples(pl.Series(only_counted))}"
        )

    # Visits come from every row, including species without scores.
    visits = raw.select("site", "visit").unique()
    keys = ["site", "visit", "species"]
    wanted = raw.filter(pl.col("species").is_in(species))
    repeated = wanted.select(keys).is_duplicated().sum()
    if repeated:
        warnings.append(
            f"{repeated} point count rows share a site, visit and species, so their "
            "counts were added up. If they are separate visits, `visit` needs to tell "
            "them apart, for example by including the time."
        )
    counts = wanted.group_by(keys).agg(
        # A sum of nothing but missing counts is missing, not 0.
        pl.when(pl.col("count").count() > 0).then(pl.col("count").sum()).alias("count")
    )
    pairs = visits.join(pl.DataFrame({"species": species}), how="cross")
    missing = pairs.join(counts, on=keys, how="anti")
    if len(missing):
        only_scored = sorted(set(species) - counted)
        detail = (
            f"{len(missing):,} of {len(pairs):,} visit and species pairs have no point "
            "count row"
        )
        if source.missing_rows is None:
            raise MissingRowsUnanswered(
                f"{detail}. Set point_counts.missing_rows to 'zero' (not detected) or "
                "'not_surveyed'."
            )
        meaning = "a count of 0" if source.missing_rows == "zero" else "not surveyed"
        warnings.append(f"{detail}, treated as {meaning}.")
        if only_scored:
            warnings.append(
                f"{len(only_scored)} species with scores never appear in the point "
                f"counts, so every visit is {meaning}. Check the spelling: "
                f"{_examples(pl.Series(only_scored))}"
            )
        fill = 0.0 if source.missing_rows == "zero" else None
        counts = pl.concat(
            [counts, missing.with_columns(count=pl.lit(fill, dtype=pl.Float64))]
        )
    return counts


def prepare(config: Config) -> Prepared:
    """Read and check every input. Raises SetupError if a project can't be built."""
    try:
        return _prepare(config)
    except (PolarsError, OSError) as error:
        raise SetupError(f"Could not read the data: {error}") from error


def _prepare(config: Config) -> Prepared:
    warnings: list[str] = []
    if not config.media.root.is_dir():
        raise SetupError(f"Media folder not found: {config.media.root}")
    sites, covariate_columns = _read_sites(config, warnings)
    all_media = _read_media(config, warnings)
    unusable = all_media.join(sites, left_on="site", right_on="__site", how="anti")
    if len(unusable):
        warnings.append(
            f"{len(unusable):,} file(s) left out because their site isn't usable: "
            f"{_examples(unusable['site'].fill_null('(blank)').unique().sort())}"
        )
    usable = all_media.join(sites, left_on="site", right_on="__site", how="semi")
    media = _build_units(config, usable)
    top = _top_scores(config, all_media, media, warnings)

    species = _with_id(top.select(name="species").unique().sort("name"))
    if config.scores.species is not None:
        absent = sorted(set(config.scores.species) - set(species["name"]))
        if absent:
            raise SetupError(f"No scores for species: {', '.join(absent)}")

    # A unit with no score for any species tells the model nothing.
    n_built = media["unit"].n_unique()
    units = (
        media.select("unit", "site", "start_at")
        .unique("unit")
        .join(top, on="unit", how="semi")
        .sort("unit")
    )
    if len(units) < n_built:
        warnings.append(
            f"{n_built - len(units):,} recording(s) or site-days left out because they "
            "have no scores."
        )
    expected = len(units) * len(species)
    if len(top) < expected:
        warnings.append(
            f"{expected - len(top):,} of {expected:,} unit and species pairs have no "
            "score. If the classifier only saved scores above a threshold, export "
            "all of them: dropping low scores biases the results."
        )

    counts = None
    if config.point_counts is not None:
        counts = _read_point_counts(config, sites, species["name"].to_list(), warnings)

    # Keep sites that have data, then encode covariates across just those.
    surveyed = units["site"].unique()
    if counts is not None:
        surveyed = pl.concat([surveyed, counts["site"].unique()]).unique()
    unsurveyed = sites.filter(~pl.col("__site").is_in(surveyed.to_list()))
    if len(unsurveyed):
        warnings.append(
            f"{len(unsurveyed)} site(s) left out because they have no data: "
            f"{_examples(unsurveyed['__site'].sort())}"
        )
    sites = sites.filter(pl.col("__site").is_in(surveyed.to_list())).sort("__site")
    encoded, encoding, constant = encode_covariates(sites, covariate_columns)
    if constant:
        warnings.append(
            f"Covariate(s) dropped because every site has the same value: "
            f"{', '.join(constant)}"
        )
    if not encoding:
        raise SetupError("No site covariate differs between sites.")
    site_ids = _with_id(sites.select(name="__site"))

    def add_site_id(frame: pl.DataFrame) -> pl.DataFrame:
        return frame.join(
            site_ids.rename({"id": "site_id", "name": "site"}), on="site", how="left"
        )

    unit_rows = add_site_id(_with_id(units))
    media_rows = _with_id(
        add_site_id(media.join(top, on="file", how="semi").sort("file"))
    )
    root = config.media.root
    media_rows = media_rows.with_columns(
        available=pl.Series(
            [(root / name).is_file() for name in media_rows["file"]], dtype=pl.Boolean
        )
    )
    missing_files = media_rows.filter(~pl.col("available"))["file"]
    if len(missing_files) == len(media_rows):
        raise SetupError(
            f"None of the media files were found in {root}. "
            f"Looked for: {_examples(missing_files)}"
        )
    if len(missing_files):
        warnings.append(
            f"{len(missing_files):,} media file(s) not found, so they can't be "
            f"reviewed. Their scores are still used: {_examples(missing_files)}"
        )

    unit_scores = (
        top.join(species.rename({"id": "species_id", "name": "species"}), on="species")
        .join(unit_rows.select("unit", unit_id="id"), on="unit")
        .join(media_rows.select("file", media_id="id"), on="file")
        .select("species_id", "unit_id", "score", "media_id", "t_start", "t_end")
        .sort("species_id", "unit_id")
    )

    pc_visits = pc_counts = None
    if counts is not None:
        visits = add_site_id(
            _with_id(counts.select("site", "visit").unique().sort("site", "visit"))
        )
        pc_visits = visits.select("id", "site_id", "visit")
        pc_counts = (
            counts.filter(pl.col("count").is_not_null())
            .join(visits.select("site", "visit", visit_id="id"), on=["site", "visit"])
            .join(species.rename({"id": "species_id", "name": "species"}), on="species")
            .select("species_id", "visit_id", "count")
            .sort("species_id", "visit_id")
        )

    def iso(column: str) -> pl.Expr:
        return pl.col(column).dt.strftime("%Y-%m-%dT%H:%M:%S").alias(column)

    return Prepared(
        sites=pl.concat([site_ids, encoded], how="horizontal"),
        media=media_rows.select(
            "id", "site_id", iso("captured_at"), "available", path="file"
        ).select("id", "site_id", "path", "captured_at", "available"),
        units=unit_rows.select("id", "site_id", iso("start_at")),
        species=species,
        unit_scores=unit_scores,
        pc_visits=pc_visits,
        pc_counts=pc_counts,
        covariates=encoding,
        warnings=warnings,
    )
