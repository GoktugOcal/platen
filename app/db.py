from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlmodel import Session, SQLModel, create_engine, func, select

from .models import (
    Delivery,
    Job,
    JobStatus,
    Role,
    ScanPage,
    ScanPreset,
    SchemaVersion,
    SupplySample,
    User,
)

def _add_columns(conn: Connection, table: str, columns: dict[str, str]) -> None:
    """ALTER TABLE ... ADD COLUMN for columns that do not exist yet (idempotent)."""
    existing = {c["name"] for c in inspect(conn).get_columns(table)}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _v03_user_quotas(conn: Connection) -> None:
    _add_columns(conn, "users", {
        "quota_pages": "INTEGER NOT NULL DEFAULT 0",
        "quota_period": "VARCHAR NOT NULL DEFAULT 'month'",
    })


def _v05_scanning(conn: Connection) -> None:
    _add_columns(conn, "job", {
        "scan_source": "VARCHAR",
        "paper_size": "VARCHAR",
        "output_format": "VARCHAR",
        "quality": "INTEGER",
        "skip_blank": "BOOLEAN NOT NULL DEFAULT FALSE",
        "preset_id": "INTEGER",
    })
    _add_columns(conn, "scanpage", {
        "rotation": "INTEGER NOT NULL DEFAULT 0",
        "crop": "VARCHAR",
        "blank": "BOOLEAN NOT NULL DEFAULT FALSE",
    })


def _v06_printing(conn: Connection) -> None:
    _add_columns(conn, "job", {
        "media": "VARCHAR",
        "orientation": "VARCHAR",
        "scaling": "VARCHAR",
        "number_up": "INTEGER NOT NULL DEFAULT 1",
        "print_quality": "VARCHAR",
        "document_pages": "INTEGER",
        "held_at": "TIMESTAMP",
        "reprint_of": "VARCHAR",
    })


# Ordered schema migrations for changes create_all() cannot do (new columns,
# renames). Index i upgrades version i -> i+1. Tables are created by create_all.
MIGRATIONS: list[Callable[[Connection], None]] = [
    _v03_user_quotas,   # 0 -> 1 (v0.3)
    _v05_scanning,      # 1 -> 2 (v0.5)
    _v06_printing,      # 2 -> 3 (v0.6)
]


class Database:
    """Small repository over SQLite (default) or Postgres. Methods are short and sync."""

    def __init__(self, url: str):
        parsed = make_url(url)
        self.is_sqlite = parsed.get_backend_name() == "sqlite"
        if self.is_sqlite:
            if parsed.database:
                Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
            self.engine = create_engine(url, connect_args={"check_same_thread": False})

            @event.listens_for(self.engine, "connect")
            def _pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        else:
            self.engine = create_engine(url, pool_pre_ping=True)

        SQLModel.metadata.create_all(self.engine)
        self._migrate()
        # Serialise writes; SQLite allows one writer and this avoids "database is locked".
        self._write_lock = threading.Lock()

    def _migrate(self) -> None:
        with Session(self.engine) as s:
            row = s.get(SchemaVersion, 1)
            if row is None:
                # Fresh database, or v0.1 (which had no version row). Migrations only add
                # what is missing, so running them all is a no-op on a fresh database.
                s.add(SchemaVersion(id=1, version=0))
                s.commit()
                current = 0
            else:
                current = row.version
        for version in range(current, len(MIGRATIONS)):
            with self.engine.begin() as conn:
                MIGRATIONS[version](conn)
            with Session(self.engine) as s:
                row = s.get(SchemaVersion, 1)
                row.version = version + 1
                s.add(row)
                s.commit()

    def ping(self) -> bool:
        with Session(self.engine) as s:
            s.exec(select(1)).one()
        return True

    def _session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    def _update(self, model, key, fields: dict[str, Any]):
        with self._write_lock, self._session() as s:
            obj = s.get(model, key)
            if obj is None:
                raise KeyError(key)
            for name, value in fields.items():
                setattr(obj, name, value)
            s.add(obj)
            s.commit()
            return obj

    def _add(self, obj):
        with self._write_lock, self._session() as s:
            s.add(obj)
            s.commit()
            return obj

    # --- jobs ---------------------------------------------------------------

    def add_job(self, job: Job) -> Job:
        return self._add(job)

    def get_job(self, job_id: str) -> Job | None:
        with self._session() as s:
            return s.get(Job, job_id)

    def update_job(self, job_id: str, **fields: Any) -> Job:
        return self._update(Job, job_id, fields)

    def list_jobs(
        self,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 200,
        user: str | None = None,
    ) -> list[Job]:
        stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
        if kind:
            stmt = stmt.where(Job.kind == kind)
        if status:
            stmt = stmt.where(Job.status == status)
        if user:
            stmt = stmt.where(Job.user == user)
        with self._session() as s:
            return list(s.exec(stmt))

    def jobs_between(self, start: datetime, end: datetime, user: str | None = None) -> list[Job]:
        stmt = select(Job).where(Job.created_at >= start, Job.created_at < end)
        if user:
            stmt = stmt.where(Job.user == user)
        with self._session() as s:
            return list(s.exec(stmt.order_by(Job.created_at)))

    def printed_pages_since(self, user: str, since: datetime,
                            exclude_job: str | None = None) -> int:
        """Pages (x copies) a user printed or has in flight since ``since``."""
        counted = (JobStatus.DONE, JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PRINTING)
        stmt = select(Job).where(Job.kind == "print", Job.user == user,
                                 Job.created_at >= since, Job.status.in_(counted))
        with self._session() as s:
            return sum((j.pages or 0) * max(j.copies, 1) for j in s.exec(stmt)
                       if j.id != exclude_job)

    def jobs_with_status(self, *statuses: str) -> list[Job]:
        with self._session() as s:
            return list(s.exec(select(Job).where(Job.status.in_(statuses))))

    def jobs_to_purge(self, finished_before: datetime) -> list[Job]:
        stmt = select(Job).where(
            Job.files_purged == False,  # noqa: E712
            Job.finished_at != None,  # noqa: E711
            Job.finished_at < finished_before,
        )
        with self._session() as s:
            return list(s.exec(stmt))

    def stale_scan_sessions(self, created_before: datetime) -> list[Job]:
        """Scan sessions and print previews nobody finished."""
        stmt = select(Job).where(Job.status == JobStatus.OPEN, Job.created_at < created_before)
        with self._session() as s:
            return list(s.exec(stmt))

    def expired_holds(self, held_before: datetime) -> list[Job]:
        stmt = select(Job).where(Job.status == JobStatus.HELD, Job.held_at < held_before)
        with self._session() as s:
            return list(s.exec(stmt))

    # --- scan pages ---------------------------------------------------------

    def list_pages(self, job_id: str) -> list[ScanPage]:
        stmt = select(ScanPage).where(ScanPage.job_id == job_id).order_by(ScanPage.position)
        with self._session() as s:
            return list(s.exec(stmt))

    def get_page(self, job_id: str, page_id: str) -> ScanPage | None:
        with self._session() as s:
            page = s.get(ScanPage, page_id)
            return page if page and page.job_id == job_id else None

    def add_page(self, job_id: str, path: str, thumb_path: str, blank: bool = False) -> ScanPage:
        with self._write_lock, self._session() as s:
            last = s.exec(
                select(func.max(ScanPage.position)).where(ScanPage.job_id == job_id)
            ).one()
            page = ScanPage(job_id=job_id, position=(last or 0) + 1, path=path,
                            thumb_path=thumb_path, blank=blank)
            s.add(page)
            s.commit()
            return page

    def reorder_pages(self, job_id: str, page_ids: list[str]) -> None:
        """Set the page order. ``page_ids`` must list every page of the job exactly once."""
        with self._write_lock, self._session() as s:
            pages = {p.id: p for p in s.exec(select(ScanPage).where(ScanPage.job_id == job_id))}
            if sorted(page_ids) != sorted(pages):
                raise ValueError("the new order must list every page once")
            for position, page_id in enumerate(page_ids, start=1):
                pages[page_id].position = position
                s.add(pages[page_id])
            s.commit()

    def update_page(self, page_id: str, **fields: Any) -> ScanPage:
        return self._update(ScanPage, page_id, fields)

    def delete_page(self, page_id: str) -> None:
        with self._write_lock, self._session() as s:
            page = s.get(ScanPage, page_id)
            if page is not None:
                s.delete(page)
                s.commit()

    # --- scan presets -------------------------------------------------------

    def list_presets(self, username: str, model=ScanPreset) -> list:
        """The user's own presets and the shared ones, by name (scan or print)."""
        stmt = select(model).where(
            (model.owner == username) | (model.owner == "")
        ).order_by(model.name)
        with self._session() as s:
            return list(s.exec(stmt))

    def get_preset(self, preset_id: int, model=ScanPreset):
        with self._session() as s:
            return s.get(model, preset_id)

    def add_preset(self, preset):
        return self._add(preset)

    def delete_preset(self, preset_id: int, model=ScanPreset) -> None:
        with self._write_lock, self._session() as s:
            preset = s.get(model, preset_id)
            if preset is not None:
                s.delete(preset)
                s.commit()

    # --- users --------------------------------------------------------------

    def count_users(self) -> int:
        with self._session() as s:
            return s.exec(select(func.count()).select_from(User)).one()

    def count_active_admins(self) -> int:
        stmt = select(func.count()).select_from(User).where(
            User.role == Role.ADMIN, User.active == True  # noqa: E712
        )
        with self._session() as s:
            return s.exec(stmt).one()

    def add_user(self, user: User) -> User:
        return self._add(user)

    def get_user(self, user_id: int) -> User | None:
        with self._session() as s:
            return s.get(User, user_id)

    def get_user_by_name(self, username: str) -> User | None:
        with self._session() as s:
            return s.exec(select(User).where(User.username == username)).first()

    def get_user_by_token_hash(self, token_hash: str) -> User | None:
        if not token_hash:
            return None
        with self._session() as s:
            return s.exec(select(User).where(User.api_token_hash == token_hash)).first()

    def list_users(self) -> list[User]:
        with self._session() as s:
            return list(s.exec(select(User).order_by(User.username)))

    def update_user(self, user_id: int, **fields: Any) -> User:
        return self._update(User, user_id, fields)

    # --- deliveries ---------------------------------------------------------

    def add_delivery(self, delivery: Delivery) -> Delivery:
        return self._add(delivery)

    def get_delivery(self, delivery_id: str) -> Delivery | None:
        with self._session() as s:
            return s.get(Delivery, delivery_id)

    def list_deliveries(self, job_id: str) -> list[Delivery]:
        stmt = select(Delivery).where(Delivery.job_id == job_id).order_by(Delivery.created_at)
        with self._session() as s:
            return list(s.exec(stmt))

    def update_delivery(self, delivery_id: str, **fields: Any) -> Delivery:
        return self._update(Delivery, delivery_id, fields)

    # --- supply samples -----------------------------------------------------

    def add_supply_samples(self, samples: list[SupplySample]) -> None:
        if not samples:
            return
        with self._write_lock, self._session() as s:
            s.add_all(samples)
            s.commit()

    def supply_samples_since(self, since: datetime) -> list[SupplySample]:
        stmt = (select(SupplySample).where(SupplySample.sampled_at >= since)
                .order_by(SupplySample.sampled_at))
        with self._session() as s:
            return list(s.exec(stmt))

    def latest_supply_samples(self) -> list[SupplySample]:
        """Most recent sample for each (printer, marker)."""
        latest = (select(SupplySample.printer, SupplySample.marker,
                         func.max(SupplySample.sampled_at).label("at"))
                  .group_by(SupplySample.printer, SupplySample.marker).subquery())
        stmt = select(SupplySample).join(
            latest,
            (SupplySample.printer == latest.c.printer)
            & (SupplySample.marker == latest.c.marker)
            & (SupplySample.sampled_at == latest.c.at),
        ).order_by(SupplySample.printer, SupplySample.marker)
        with self._session() as s:
            return list(s.exec(stmt))
