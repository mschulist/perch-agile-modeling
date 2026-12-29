"""The `setup` command: collect the config, check the data, build the project."""

from pathlib import Path
from typing import TYPE_CHECKING

from agile_review import prompts
from agile_review.config import CONFIG_FILENAME, DB_FILENAME, Config
from agile_review.errors import SetupError

if TYPE_CHECKING:
    from agile_review.ingest.prepare import Prepared


def _print_report(config: Config, prepared: "Prepared") -> None:
    units = "recordings" if config.media.kind == "audio" else "site-days"
    print("\nReady to build:")
    print(f"  Sites:       {len(prepared.sites):,}")
    print(f"  Review units: {len(prepared.units):,} {units}")
    print(f"  Species:     {len(prepared.species):,}")
    if prepared.pc_visits is not None:
        print(f"  Point count visits: {len(prepared.pc_visits):,}")
    print("  Covariates:")
    for item in prepared.covariates:
        note = (
            f"standardized, mean {item['mean']:g}, sd {item['sd']:g}"
            if item["kind"] == "number"
            else f"0/1, compared with {item['reference']!r}"
        )
        print(f"    {item['name']} ({note})")
    if prepared.warnings:
        print("\nPlease check:")
        for warning in prepared.warnings:
            print(f"  - {warning}")
    print()


def run_setup(project: Path, config_path: Path | None, assume_yes: bool) -> None:
    from agile_review.db import count_labels
    from agile_review.ingest.prepare import MissingRowsUnanswered, prepare
    from agile_review.ingest.write import write_database

    project = project.expanduser().resolve()
    saved_config = project / CONFIG_FILENAME
    database = project / DB_FILENAME
    rebuilding = database.exists()
    if rebuilding and (n_labels := count_labels(database)):
        raise SetupError(
            f"This project already has {n_labels} label(s), so setup won't rebuild "
            "it. Use a new folder for new data or scores."
        )

    if config_path is not None:
        config = Config.load(config_path)
    elif saved_config.exists() and (
        assume_yes
        or prompts.ask_yes_no(f"Use the settings in {saved_config}?", default=True)
    ):
        config = Config.load(saved_config)
    elif assume_yes:
        raise SetupError(
            "--yes needs --config, or a config.yaml in the project folder."
        )
    else:
        config = prompts.ask_config()

    project.mkdir(parents=True, exist_ok=True)
    if not rebuilding:
        # Saved before checking the data, so a problem there doesn't lose answers.
        config.save(saved_config)

    print("\nReading and checking the data...")
    try:
        prepared = prepare(config)
    except MissingRowsUnanswered as problem:
        if assume_yes or config.point_counts is None:
            raise
        answer = prompts.ask_missing_rows(str(problem))
        config.point_counts.missing_rows = answer  # type: ignore[assignment]
        prepared = prepare(config)
    _print_report(config, prepared)

    question = "Replace the existing project?" if rebuilding else "Build the project?"
    if not assume_yes and not prompts.ask_yes_no(question, default=not rebuilding):
        print("Nothing was built.")
        return
    write_database(prepared, config, database)
    config.save(saved_config)
    print(f"Project ready: {project}")
