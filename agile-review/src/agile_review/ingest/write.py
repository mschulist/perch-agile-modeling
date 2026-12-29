"""Writing a prepared project to SQLite."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
from sqlalchemy import Connection, insert

from agile_review import db
from agile_review.config import Config
from agile_review.ingest.prepare import Prepared

CHUNK_ROWS = 100_000


def _insert_frame(connection: Connection, table: str, frame: pl.DataFrame) -> None:
    """Insert whole frames through the driver: far faster than the ORM."""
    columns = ", ".join(frame.columns)
    marks = ", ".join("?" * len(frame.columns))
    statement = f"INSERT INTO {table} ({columns}) VALUES ({marks})"
    for chunk in frame.iter_slices(CHUNK_ROWS):
        connection.exec_driver_sql(statement, chunk.rows())


def write_database(prepared: Prepared, config: Config, path: Path) -> None:
    """Build the database beside `path`, then move it into place.

    An interrupted setup therefore never leaves a half-built project.
    """
    temporary = path.with_name(path.name + ".building")
    temporary.unlink(missing_ok=True)
    engine = db.open_engine(temporary)
    try:
        db.Base.metadata.create_all(engine)
        with engine.begin() as connection:
            names = [item["name"] for item in prepared.covariates]
            covariates = [
                json.dumps(row) for row in prepared.sites.select(names).to_dicts()
            ]
            sites = prepared.sites.select("id", "name").with_columns(
                covariates=pl.Series(covariates, dtype=pl.String)
            )
            _insert_frame(connection, "sites", sites)
            _insert_frame(connection, "media", prepared.media)
            _insert_frame(connection, "units", prepared.units)
            _insert_frame(connection, "species", prepared.species)
            _insert_frame(connection, "unit_scores", prepared.unit_scores)
            if prepared.pc_visits is not None and prepared.pc_counts is not None:
                _insert_frame(connection, "pc_visits", prepared.pc_visits)
                _insert_frame(connection, "pc_counts", prepared.pc_counts)
            meta = {
                "schema_version": db.SCHEMA_VERSION,
                "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "config": config.model_dump(mode="json"),
                "covariates": prepared.covariates,
            }
            connection.execute(
                insert(db.Meta), [{"key": k, "value": v} for k, v in meta.items()]
            )
    except BaseException:
        engine.dispose()
        temporary.unlink(missing_ok=True)
        raise
    engine.dispose()
    # Left over from the database being replaced, and invalid for the new one.
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    os.replace(temporary, path)
    # WAL lets the review page read while a model fit or label is being saved.
    engine = db.open_engine(path)
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode = WAL")
    engine.dispose()
