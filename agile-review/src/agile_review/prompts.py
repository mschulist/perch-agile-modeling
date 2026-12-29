"""The questions `setup` asks."""

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agile_review.config import Config
from agile_review.errors import SetupError
from agile_review.ingest.prepare import score_range
from agile_review.ingest.tables import table_columns


def ask(question: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        answer = input(f"{question}{suffix}: ").strip() or (default or "")
        if answer:
            return answer
        print("  Please enter a value.")


def ask_choice(
    question: str, choices: Sequence[str], default: str | None = None
) -> str:
    while True:
        answer = ask(f"{question} ({'/'.join(choices)})", default).lower()
        if answer in choices:
            return answer
        print(f"  Please enter one of: {', '.join(choices)}")


def ask_yes_no(question: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        answer = input(f"{question} [{hint}]: ").strip().lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("  Please enter y or n.")


def _ask_path(question: str, folder: bool = False) -> Path:
    while True:
        # Dragging a file into a terminal adds quotes or escapes its spaces.
        answer = ask(question).strip("'\"").replace("\\ ", " ")
        path = Path(os.path.abspath(Path(answer).expanduser()))
        if path.is_dir() if folder else path.exists():
            return path
        print(f"  Not found: {path}")


def _ask_table(question: str) -> tuple[Path, list[str]]:
    while True:
        path = _ask_path(question)
        try:
            columns = table_columns(path)
        except SetupError as error:
            print(f"  {error}")
            continue
        print(f"  Columns: {', '.join(columns)}")
        return path, columns


def _ask_column(
    meaning: str, columns: Sequence[str], guesses: Sequence[str], optional: bool = False
) -> str | None:
    lowered = {name.lower(): name for name in columns}
    guess = next((lowered[g] for g in guesses if g in lowered), None)
    if optional and guess is None:
        guess = "none"
    hint = " (or 'none')" if optional else ""
    while True:
        answer = ask(f"  Column with the {meaning}{hint}", guess)
        if answer in columns:
            return answer
        if optional and answer.lower() == "none":
            return None
        print(f"  No column named {answer!r}.")


def _ask_number(question: str, default: float, low: float, high: float) -> float:
    while True:
        try:
            value = float(ask(question, f"{default:g}"))
        except ValueError:
            value = float("nan")
        if low < value < high:
            return value
        print(f"  Please enter a number between {low:g} and {high:g}.")


FILE = ("file", "filename", "path", "filepath", "recording")
SITE = ("site", "site_id", "location", "deployment", "point")
SPECIES = ("species", "label", "species_code", "class")
DATETIME = ("datetime", "date_time", "timestamp", "captured_at", "date")


def ask_config() -> Config:
    """Ask for everything in the config, checking each file as it is named."""
    values: dict[str, Any] = {}
    print("Occupancy model: cs = classifier scores, comb = scores + point counts")
    values["model"] = ask_choice("Model", ("cs", "comb"))
    kind = ask_choice("Media kind", ("audio", "image"))
    audio = kind == "audio"
    root = _ask_path("Folder with the media files", folder=True)

    path, columns = _ask_table(
        "\nScore file (one row per window or image, per species)"
    )
    scores: dict[str, Any] = {
        "path": path,
        "columns": {
            "file": _ask_column("file name", columns, FILE),
            "species": _ask_column("species", columns, SPECIES),
            "score": _ask_column("score", columns, ("score", "logit", "logits")),
        },
    }
    if audio:
        starts = ("start_s", "timestamp_s", "window_start_s", "window_start", "start")
        ends = ("end_s", "window_end_s", "window_end", "end")
        mapping = scores["columns"]
        mapping["start_s"] = _ask_column("window start in seconds", columns, starts)
        mapping["end_s"] = _ask_column(
            "window end in seconds", columns, ends, optional=True
        )
        if mapping["end_s"] is None:
            scores["window_s"] = _ask_number("  Window length in seconds", 5, 0, 3600)

    values["scores"] = scores

    path, columns = _ask_table("\nMedia table (one row per file, with its site)")
    values["media"] = {
        "kind": kind,
        "root": root,
        "table": path,
        "columns": {
            "file": _ask_column("file name", columns, FILE),
            "site": _ask_column("site", columns, SITE),
            "datetime": _ask_column("date and time", columns, DATETIME, optional=audio),
        },
    }

    path, columns = _ask_table("\nSite table (one row per site, with its covariates)")
    site_column = _ask_column("site", columns, SITE)
    covariates = [name for name in columns if name != site_column]
    print(f"  Occupancy covariates: {', '.join(covariates) or '(none)'}")
    excluded: list[str] = []
    while covariates:
        answer = input("  Columns to leave out, separated by commas [none]: ").strip()
        excluded = [name.strip() for name in answer.split(",") if name.strip()]
        if excluded == ["none"]:
            excluded = []
        unknown = [name for name in excluded if name not in covariates]
        if not unknown:
            break
        print(f"  Not a covariate: {', '.join(unknown)}")
    values["sites"] = {
        "table": path,
        "site_column": site_column,
        "exclude_columns": excluded,
    }

    if values["model"] == "comb":
        path, columns = _ask_table(
            "\nPoint count table (one row per visit, per species)"
        )
        visits = ("visit", "visit_id", "survey", *DATETIME)
        values["point_counts"] = {
            "table": path,
            "columns": {
                "site": _ask_column("site", columns, SITE),
                "visit": _ask_column("visit", columns, visits),
                "species": _ask_column("species", columns, SPECIES),
                "count": _ask_column("count", columns, ("count", "n", "abundance")),
            },
        }

    print()
    config = Config.model_validate(values)
    low, high = score_range(config)
    if (
        low >= 0
        and high <= 1
        and ask_yes_no(
            f"Scores range from {low:g} to {high:g}, like probabilities. Convert them "
            "to logits?",
            default=True,
        )
    ):
        config.scores.transform = "logit"
    config.review.expected_prevalence = _ask_number(
        "Rough share of top windows or images that are real detections", 0.01, 0, 1
    )
    return config


def ask_missing_rows(problem: str) -> str:
    print(problem.split(". Set ")[0] + ".")
    return ask_choice(
        "Does a missing row mean a count of zero, or not_surveyed?",
        ("zero", "not_surveyed"),
    )
