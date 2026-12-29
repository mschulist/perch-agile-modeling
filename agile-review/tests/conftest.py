"""A small simulated dataset, written the way a user would provide it."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

Row = dict[str, Any]

SPECIES = ["owl", "wren"]


@dataclass
class Dataset:
    folder: Path
    values: dict[str, Any]

    @property
    def config_path(self) -> Path:
        path = self.folder / "input.yaml"
        path.write_text(yaml.safe_dump(self.values))
        return path

    def edit(self, name: str, change: Callable[[pl.DataFrame], pl.DataFrame]) -> None:
        """Rewrite one CSV table with `change(frame)`."""
        path = self.folder / name
        change(pl.read_csv(path, infer_schema=False)).write_csv(path)


@pytest.fixture
def audio(tmp_path: Path) -> Dataset:
    """comb: 3 sites, 2 recordings each, 4 windows, 2 species, 2 count visits."""
    root = tmp_path / "audio"
    media: list[Row] = []
    scores: list[Row] = []
    counts: list[Row] = []
    for s in range(3):
        for r in range(2):
            name = f"S{s}/rec{r}.wav"
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).touch()
            media.append(
                {"file": name, "site": f"S{s}", "recorded": f"2026-05-0{r + 1} 06:00"}
            )
            for w in range(4):
                for k, species in enumerate(SPECIES):
                    # The top window is number `r + k`.
                    top = 10.0 + s if w == r + k else 0.0
                    scores.append(
                        {
                            "filename": name,
                            "timestamp_s": w * 5.0,
                            "label": species,
                            "logit": top - 5.0 - w / 10,
                        }
                    )
        for visit in ("a", "b"):
            counts.append({"site": f"S{s}", "visit": visit, "species": "owl", "n": s})
    pl.DataFrame(scores).write_parquet(tmp_path / "scores.parquet")
    pl.DataFrame(media).write_csv(tmp_path / "media.csv")
    pl.DataFrame(counts).write_csv(tmp_path / "counts.csv")
    pl.DataFrame(
        {
            "site": ["S0", "S1", "S2"],
            "elevation": [100, 200, 300],
            "habitat": ["forest", "meadow", "forest"],
        }
    ).write_csv(tmp_path / "sites.csv")
    return Dataset(
        tmp_path,
        {
            "model": "comb",
            "media": {
                "kind": "audio",
                "root": "audio",
                "table": "media.csv",
                "columns": {"datetime": "recorded"},
            },
            "scores": {
                "path": "scores.parquet",
                "columns": {
                    "file": "filename",
                    "start_s": "timestamp_s",
                    "species": "label",
                    "score": "logit",
                },
            },
            "sites": {"table": "sites.csv"},
            "point_counts": {
                "table": "counts.csv",
                "columns": {"count": "n"},
                "missing_rows": "zero",
            },
        },
    )


@pytest.fixture
def images(tmp_path: Path) -> Dataset:
    """cs: 2 sites, 2 days each, 3 images a day, 1 species."""
    root = tmp_path / "images"
    root.mkdir()
    media: list[Row] = []
    scores: list[Row] = []
    for s in range(2):
        for d in range(2):
            for i in range(3):
                name = f"{s}_{d}_{i}.jpg"
                (root / name).touch()
                media.append(
                    {
                        "file": name,
                        "site": f"C{s}",
                        "taken": f"2026:07:0{d + 1} 2{i}:30:00",
                    }
                )
                scores.append({"file": name, "species": "fox", "score": i - 1.5})
    pl.DataFrame(scores).write_csv(tmp_path / "scores.csv")
    pl.DataFrame(media).write_csv(tmp_path / "media.csv")
    pl.DataFrame({"site": ["C0", "C1"], "canopy": [0.2, 0.8]}).write_csv(
        tmp_path / "sites.csv"
    )
    return Dataset(
        tmp_path,
        {
            "model": "cs",
            "media": {
                "kind": "image",
                "root": "images",
                "table": "media.csv",
                "columns": {"datetime": "taken"},
            },
            "scores": {"path": "scores.csv"},
            "sites": {"table": "sites.csv"},
        },
    )
