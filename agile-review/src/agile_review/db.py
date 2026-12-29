"""The project database.

Setup fills the data tables once. Reviewing only writes to `rounds`, `queue`
and `labels`.
"""

from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Engine,
    ForeignKey,
    Index,
    UniqueConstraint,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 10_000


class Base(DeclarativeBase):
    pass


class Meta(Base):
    """Facts about the project: schema version, config used, covariate encoding."""

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


class Site(Base):
    __tablename__ = "sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    # Encoded and standardized. `meta.covariates` says how to convert back.
    covariates: Mapped[dict[str, float]] = mapped_column(JSON)


class Media(Base):
    """Files that hold the top window or image of at least one unit."""

    __tablename__ = "media"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id"))
    # Relative to `media.root` in the config.
    path: Mapped[str] = mapped_column(unique=True)
    captured_at: Mapped[str | None] = mapped_column()
    # False when the file was not found during setup, so it can't be reviewed.
    available: Mapped[bool] = mapped_column()


class Unit(Base):
    """One visit in the occupancy model: a recording, or a site-day of images."""

    __tablename__ = "units"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id"), index=True)
    start_at: Mapped[str | None] = mapped_column()


class Species(Base):
    __tablename__ = "species"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)


class UnitScore(Base):
    """The top score of a unit, and the window or image it came from."""

    __tablename__ = "unit_scores"
    # Clustered by species: a model fit reads every unit of one species.
    __table_args__ = ({"sqlite_with_rowid": False},)

    species_id: Mapped[int] = mapped_column(ForeignKey("species.id"), primary_key=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("units.id"), primary_key=True)
    score: Mapped[float] = mapped_column()
    media_id: Mapped[int] = mapped_column(ForeignKey("media.id"))
    t_start: Mapped[float | None] = mapped_column()
    t_end: Mapped[float | None] = mapped_column()


class PointCountVisit(Base):
    __tablename__ = "pc_visits"
    __table_args__ = (UniqueConstraint("site_id", "visit"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id"))
    visit: Mapped[str] = mapped_column()


class PointCount(Base):
    """A missing row means the species was not surveyed on that visit."""

    __tablename__ = "pc_counts"
    __table_args__ = ({"sqlite_with_rowid": False},)

    species_id: Mapped[int] = mapped_column(ForeignKey("species.id"), primary_key=True)
    visit_id: Mapped[int] = mapped_column(ForeignKey("pc_visits.id"), primary_key=True)
    # The original count. Models use `count >= 1`.
    count: Mapped[float] = mapped_column()


class Round(Base):
    """One model fit and the batch it chose."""

    __tablename__ = "rounds"
    __table_args__ = (UniqueConstraint("species_id", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    species_id: Mapped[int] = mapped_column(ForeignKey("species.id"))
    number: Mapped[int] = mapped_column()
    strategy: Mapped[str | None] = mapped_column()
    status: Mapped[str] = mapped_column()
    seed: Mapped[int] = mapped_column()
    settings: Mapped[dict[str, Any]] = mapped_column(JSON)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column()
    created_at: Mapped[str] = mapped_column()
    finished_at: Mapped[str | None] = mapped_column()


class QueueItem(Base):
    __tablename__ = "queue"

    round_id: Mapped[int] = mapped_column(ForeignKey("rounds.id"), primary_key=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("units.id"), primary_key=True)
    position: Mapped[int] = mapped_column()
    utility: Mapped[float | None] = mapped_column()


class Label(Base):
    """Append-only: the newest label of a species and unit is the current one."""

    __tablename__ = "labels"
    __table_args__ = (
        CheckConstraint("value IN ('present', 'absent', 'unsure', 'cleared')"),
        Index("ix_labels_species_unit", "species_id", "unit_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    species_id: Mapped[int] = mapped_column(ForeignKey("species.id"))
    unit_id: Mapped[int] = mapped_column(ForeignKey("units.id"))
    value: Mapped[str] = mapped_column()
    media_id: Mapped[int] = mapped_column(ForeignKey("media.id"))
    t_start: Mapped[float | None] = mapped_column()
    t_end: Mapped[float | None] = mapped_column()
    reviewer: Mapped[str] = mapped_column()
    round_id: Mapped[int | None] = mapped_column(ForeignKey("rounds.id"))
    created_at: Mapped[str] = mapped_column()


def _configure_connection(connection: Any, _record: Any) -> None:
    cursor = connection.cursor()
    # SQLite needs foreign keys turned on for every connection.
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    cursor.close()


def open_engine(path: Path) -> Engine:
    engine = create_engine(f"sqlite:///{path}")
    event.listen(engine, "connect", _configure_connection)
    return engine


def count_labels(path: Path) -> int:
    engine = open_engine(path)
    try:
        with Session(engine) as session:
            return session.scalar(select(func.count()).select_from(Label)) or 0
    finally:
        engine.dispose()
