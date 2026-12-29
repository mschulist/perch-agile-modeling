"""The project's `config.yaml`."""

import os
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agile_review.errors import SetupError

CONFIG_FILENAME = "config.yaml"
DB_FILENAME = "project.db"


class _Section(BaseModel):
    # A misspelled setting should be an error, not silently ignored.
    model_config = ConfigDict(extra="forbid")


class MediaColumns(_Section):
    file: str = "file"
    site: str = "site"
    datetime: str | None = None


class Media(_Section):
    kind: Literal["audio", "image"]
    root: Path
    table: Path
    columns: MediaColumns = MediaColumns()
    # Only needed when dates are not ISO-like, e.g. "%m/%d/%Y %H:%M".
    datetime_format: str | None = None


class ScoreColumns(_Section):
    file: str = "file"
    start_s: str | None = None
    end_s: str | None = None
    species: str = "species"
    score: str = "score"


class Scores(_Section):
    path: Path
    columns: ScoreColumns = ScoreColumns()
    # Audio only, used when there is no end_s column.
    window_s: float = Field(default=5.0, gt=0)
    transform: Literal["none", "logit"] = "none"
    # None keeps every species in the file.
    species: list[str] | None = None


class Sites(_Section):
    table: Path
    site_column: str = "site"
    # Every other column is an occupancy covariate.
    exclude_columns: list[str] = []


class Units(_Section):
    max_per_site: int | None = Field(default=None, ge=1)


class PointCountColumns(_Section):
    site: str = "site"
    visit: str = "visit"
    species: str = "species"
    count: str = "count"


class PointCounts(_Section):
    table: Path
    columns: PointCountColumns = PointCountColumns()
    # What it means when a visit has no row for a species. None = not answered,
    # which setup accepts only if no rows are missing.
    missing_rows: Literal["zero", "not_surveyed"] | None = None


class Review(_Section):
    batch_size: int = Field(default=10, ge=1)
    context_s: float = Field(default=2.0, ge=0)
    expected_prevalence: float = Field(default=0.01, gt=0, lt=1)
    target: Literal["combined", "site_occupancy"] = "combined"


class Mcmc(_Section):
    chains: int = Field(default=1, ge=1)
    warmup: int = Field(default=300, ge=1)
    samples: int = Field(default=300, ge=1)


class Config(_Section):
    version: Literal[1] = 1
    model: Literal["cs", "comb"]
    media: Media
    scores: Scores
    sites: Sites
    units: Units = Units()
    point_counts: PointCounts | None = None
    review: Review = Review()
    mcmc: Mcmc = Mcmc()

    @model_validator(mode="after")
    def _check_consistent(self) -> Self:
        if self.model == "comb" and self.point_counts is None:
            raise ValueError("model 'comb' needs a point_counts section")
        if self.model == "cs" and self.point_counts is not None:
            raise ValueError("point_counts is only used by model 'comb'")
        if self.media.kind == "audio" and self.scores.columns.start_s is None:
            raise ValueError("audio needs scores.columns.start_s")
        if self.media.kind == "image" and self.media.columns.datetime is None:
            raise ValueError("images need media.columns.datetime")
        return self

    def resolve_paths(self, base: Path) -> "Config":
        """Return a copy whose data paths are absolute, relative to `base`."""
        config = self.model_copy(deep=True)

        def absolute(path: Path) -> Path:
            # Keep symlinks intact so prefixes written by the user still match.
            return Path(os.path.abspath(base / path.expanduser()))

        config.media.root = absolute(config.media.root)
        config.media.table = absolute(config.media.table)
        config.scores.path = absolute(config.scores.path)
        config.sites.table = absolute(config.sites.table)
        if config.point_counts is not None:
            config.point_counts.table = absolute(config.point_counts.table)
        return config

    def save(self, path: Path) -> None:
        path.write_text(yaml.safe_dump(self.model_dump(mode="json"), sort_keys=False))

    @classmethod
    def load(cls, path: Path) -> "Config":
        try:
            values = yaml.safe_load(path.read_text())
            return cls.model_validate(values).resolve_paths(
                Path(os.path.abspath(path)).parent
            )
        except FileNotFoundError:
            raise SetupError(f"Config file not found: {path}") from None
        except yaml.YAMLError as error:
            raise SetupError(f"{path} is not valid YAML: {error}") from None
        except ValidationError as error:
            details = "\n".join(
                f"  {'.'.join(map(str, item['loc'])) or 'config'}: {item['msg']}"
                for item in error.errors()
            )
            raise SetupError(f"Problems in {path}:\n{details}") from None
