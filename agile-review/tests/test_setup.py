import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from agile_review.cli import main
from agile_review.config import Config
from agile_review.errors import SetupError
from agile_review.ingest.prepare import Prepared, prepare
from tests.conftest import Dataset


def prepared(dataset: Dataset) -> Prepared:
    return prepare(Config.load(dataset.config_path))


def build(dataset: Dataset) -> Path:
    project = dataset.folder / "project"
    main(["setup", str(project), "--config", str(dataset.config_path), "--yes"])
    return project


def rows(project: Path, sql: str) -> list[Any]:
    connection = sqlite3.connect(project / "project.db")
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def answer_with(monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> Iterator[str]:
    remaining = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(remaining))
    return remaining


def warned(result: Prepared, words: str) -> bool:
    return any(words in warning for warning in result.warnings)


def test_audio_project(audio: Dataset) -> None:
    project = build(audio)
    top = rows(
        project,
        """SELECT m.path, sp.name, s.score, s.t_start, s.t_end
           FROM unit_scores s JOIN media m ON m.id = s.media_id
           JOIN species sp ON sp.id = s.species_id ORDER BY m.path, sp.name""",
    )
    assert len(top) == 12
    assert top[0] == ("S0/rec0.wav", "owl", 5.0, 0.0, 5.0)
    assert top[3] == ("S0/rec1.wav", "wren", pytest.approx(4.8), 10.0, 15.0)
    assert rows(project, "SELECT start_at FROM units LIMIT 1") == [
        ("2026-05-01T06:00:00",)
    ]
    assert rows(project, "PRAGMA foreign_key_check") == []
    # 6 owl rows given, 6 wren rows filled with zeros.
    assert rows(project, "SELECT count(*), sum(count) FROM pc_counts") == [(12, 6.0)]

    covariates = [
        json.loads(c) for (c,) in rows(project, "SELECT covariates FROM sites")
    ]
    assert [c["habitat=meadow"] for c in covariates] == [0, 1, 0]
    assert sum(c["elevation"] for c in covariates) == pytest.approx(0)
    assert covariates[2]["elevation"] == pytest.approx(1.2247, abs=1e-3)


def test_image_units_are_site_days(images: Dataset) -> None:
    project = build(images)
    assert rows(project, "SELECT count(*) FROM units") == [(4,)]
    assert rows(
        project,
        """SELECT m.path, s.score, s.t_start FROM unit_scores s
           JOIN media m ON m.id = s.media_id ORDER BY m.path""",
    ) == [(f"{s}_{d}_2.jpg", 0.5, None) for s in range(2) for d in range(2)]


def test_ties_go_to_the_earliest_window(audio: Dataset) -> None:
    path = audio.folder / "scores.parquet"
    pl.read_parquet(path).with_columns(logit=pl.lit(1.0)).reverse().write_parquet(path)
    assert prepared(audio).unit_scores["t_start"].unique().to_list() == [0.0]


def test_saved_config_rebuilds_the_same_project(audio: Dataset) -> None:
    project = build(audio)
    before = rows(project, "SELECT * FROM unit_scores")
    main(["setup", str(project), "--yes"])
    assert rows(project, "SELECT * FROM unit_scores") == before


def test_refuses_to_rebuild_with_labels(audio: Dataset) -> None:
    project = build(audio)
    connection = sqlite3.connect(project / "project.db")
    connection.execute(
        "INSERT INTO labels (species_id, unit_id, value, media_id, reviewer, created_at)"
        " VALUES (1, 1, 'present', 1, 'me', 'now')"
    )
    connection.commit()
    connection.close()
    with pytest.raises(SystemExit, match="already has 1 label"):
        build(audio)
    assert rows(project, "SELECT count(*) FROM labels") == [(1,)]


def test_failed_rebuild_keeps_the_old_project(
    audio: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = build(audio)
    config = (project / "config.yaml").read_text()

    def fail(*_args: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr("agile_review.ingest.write._insert_frame", fail)
    with pytest.raises(RuntimeError):
        build(audio)
    assert rows(project, "SELECT count(*) FROM units") == [(6,)]
    assert (project / "config.yaml").read_text() == config
    assert not (project / "project.db.building").exists()


def test_reports_problems_but_continues(audio: Dataset) -> None:
    audio.edit("sites.csv", lambda t: t.with_columns(
        elevation=pl.when(pl.col("site") != "S2").then("elevation")
    ))  # fmt: skip
    audio.edit("media.csv", lambda t: t.filter(pl.col("file") != "S0/rec1.wav"))
    (audio.folder / "audio/S1/rec0.wav").unlink()
    result = prepared(audio)
    assert len(result.sites) == 2
    assert len(result.units) == 3
    assert result.media.filter(~pl.col("available"))["path"].to_list() == [
        "S1/rec0.wav"
    ]
    assert warned(result, "covariate is missing: S2")
    assert warned(result, "aren't in the media table: S0/rec1.wav")
    assert warned(result, "not found")
    assert warned(result, "never appear in the point counts")


def test_not_surveyed_leaves_rows_out(audio: Dataset) -> None:
    audio.values["point_counts"]["missing_rows"] = "not_surveyed"
    counts = prepared(audio).pc_counts
    assert counts is not None and len(counts) == 6


def test_repeated_point_counts_are_added_up(audio: Dataset) -> None:
    audio.edit("counts.csv", lambda t: pl.concat([t, t]))
    result = prepared(audio)
    assert result.pc_counts is not None
    assert result.pc_counts["count"].sum() == 12
    assert warned(result, "added up")


def test_missing_score_rows_are_reported(audio: Dataset) -> None:
    path = audio.folder / "scores.parquet"
    pl.read_parquet(path).filter(
        (pl.col("label") != "owl") | (pl.col("filename") != "S0/rec0.wav")
    ).write_parquet(path)
    assert warned(prepared(audio), "1 of 12 unit and species pairs have no score")


def test_probabilities_become_logits(images: Dataset) -> None:
    images.edit("scores.csv", lambda t: t.with_columns(score=pl.lit("0.5")))
    assert warned(prepared(images), "between 0 and 1")
    images.values["scores"]["transform"] = "logit"
    assert prepared(images).unit_scores["score"].to_list() == [0.0] * 4


def test_subsample_is_repeatable(audio: Dataset) -> None:
    audio.values["units"] = {"max_per_site": 1}
    first, second = prepared(audio), prepared(audio)
    assert len(first.units) == 3
    assert first.unit_scores.equals(second.unit_scores)


def test_text_ids_and_absolute_paths(images: Dataset) -> None:
    root = images.folder / "images"
    ids = {"C0": "007", "C1": "010"}
    for name in ("media.csv", "sites.csv"):
        images.edit(name, lambda t: t.with_columns(pl.col("site").replace(ids)))
    images.edit(
        "scores.csv",
        lambda t: t.with_columns(file=pl.format("{}/{}", pl.lit(str(root)), "file")),
    )
    assert prepared(images).sites["name"].to_list() == ["007", "010"]


def test_utc_offset_keeps_the_local_day(images: Dataset) -> None:
    images.edit(
        "media.csv",
        lambda t: t.with_columns(taken=pl.lit("2026-07-01T23:30:00-05:00")),
    )
    assert prepared(images).units["start_at"].unique().to_list() == [
        "2026-07-01T00:00:00"
    ]


@pytest.mark.parametrize(
    ("section", "change", "message"),
    [
        ("scores", {"path": "nope.csv"}, "File not found"),
        ("scores", {"columns": {"start_s": "start"}}, "has no column"),
        ("scores", {"species": ["owl", "dodo"]}, "No scores for species: dodo"),
        ("scores", {"transform": "logit"}, "aren't probabilities"),
        ("sites", {"exclude_columns": ["elevation", "habitat"]}, "no covariate"),
        ("media", {"rooot": "x"}, "Extra inputs"),
        ("point_counts", {"missing_rows": None}, "missing_rows"),
    ],
)
def test_clear_errors(
    audio: Dataset, section: str, change: dict[str, Any], message: str
) -> None:
    audio.values[section].update(change)
    with pytest.raises(SetupError, match=message):
        prepared(audio)


def test_no_matching_files_shows_examples(audio: Dataset) -> None:
    audio.edit("media.csv", lambda t: t.with_columns(file=pl.col("file") + "x"))
    with pytest.raises(SetupError, match=r"S0/rec0\.wavx"):
        prepared(audio)


def test_prompted_comb_setup(
    audio: Dataset, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = audio.folder
    project = folder / "project"
    answers = [
        "comb",
        "audio",
        str(folder / "audio"),
        str(folder / "missing.parquet"),  # asked again
        str(folder / "scores.parquet"),
        *["", "", "", "", "", ""],  # guessed columns, no end column, 5 s windows
        str(folder / "media.csv"),
        *["", "", "recorded"],
        str(folder / "sites.csv"),
        *["", ""],
        str(folder / "counts.csv"),
        *["", "", "", ""],
        "0.05",
        "zero",
        "y",
    ]
    remaining = answer_with(monkeypatch, answers)
    main(["setup", str(project)])
    assert list(remaining) == []
    assert "Project ready" in capsys.readouterr().out
    config = Config.load(project / "config.yaml")
    assert config.point_counts is not None
    assert config.point_counts.missing_rows == "zero"
    assert config.review.expected_prevalence == 0.05
    assert rows(project, "SELECT count(*) FROM unit_scores") == [(12,)]


def test_declining_builds_nothing(
    images: Dataset, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = images.folder / "project"
    answer_with(monkeypatch, ["n"])
    main(["setup", str(project), "--config", str(images.config_path)])
    assert not (project / "project.db").exists()


def test_symlinked_media_root_strips_both_prefixes(images: Dataset) -> None:
    real_root = images.folder / "images"
    link_root = images.folder / "images_link"
    link_root.symlink_to(real_root)
    images.values["media"]["root"] = str(link_root)
    # Mix symlink and resolved absolute prefixes across the two tables.
    images.edit(
        "media.csv",
        lambda t: t.with_columns(
            file=pl.when(pl.int_range(pl.len()) % 2 == 0)
            .then(pl.format("{}/{}", pl.lit(str(link_root)), "file"))
            .otherwise(pl.format("{}/{}", pl.lit(str(real_root.resolve())), "file"))
        ),
    )
    images.edit(
        "scores.csv",
        lambda t: t.with_columns(
            file=pl.format("{}/{}", pl.lit(str(link_root)), "file")
        ),
    )
    result = prepared(images)
    assert len(result.units) == 4
    assert result.media["available"].all()


def test_ask_yes_no_reprompts_on_invalid_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agile_review.prompts import ask_yes_no

    remaining = answer_with(monkeypatch, ["maybe", "yep", "yes"])
    assert ask_yes_no("Continue?", default=False) is True
    assert list(remaining) == []
    assert capsys.readouterr().out.count("Please enter y or n.") == 2
