"""Database engine, session management, and schema initialization (SQLite + PostgreSQL-ready)."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from autointernship.config import Settings
from autointernship.models import Base


def make_engine(database_url: str | None = None, settings: Settings | None = None) -> Engine:
    s = settings or Settings()
    url = database_url or s.database_url
    connect_args: dict = {}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        if url.startswith("sqlite:///") and not url.endswith(":memory:"):
            db_path = Path(url[len("sqlite:///"):])
            db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True, future=True)

    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _conn_record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.close()

    return engine


class Database:
    """Thin database wrapper supporting both SQLite and PostgreSQL connection URLs."""

    def __init__(self, database_url: str | None = None, settings: Settings | None = None) -> None:
        self.engine = make_engine(database_url=database_url, settings=settings)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def init_db(self) -> None:
        Base.metadata.create_all(bind=self.engine)
        if str(self.engine.url).startswith("sqlite"):
            migrations = {
                "job_postings": [
                    ("internship_dates", "VARCHAR(200) DEFAULT ''"),
                    ("work_mode", "VARCHAR(32) DEFAULT 'unknown'"),
                ],
                "job_evaluations": [
                    ("batch_evidence", "VARCHAR(300) DEFAULT 'not stated'"),
                    ("verify_batch_manually", "BOOLEAN DEFAULT 0"),
                    ("role_family_match", "BOOLEAN DEFAULT 1"),
                    ("first_reported_date", "VARCHAR(32) DEFAULT ''"),
                    ("score_breakdown", "JSON DEFAULT '{}'"),
                    ("track_scores", "JSON DEFAULT '{}'"),
                    ("track_reason", "VARCHAR(400) DEFAULT ''"),
                ],
                "resume_artifacts": [
                    ("tex_path", "VARCHAR(1000) DEFAULT ''"),
                ],
            }
            with self.engine.begin() as conn:
                for table, alters in migrations.items():
                    cols = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()}
                    for col, ddl in alters:
                        if col not in cols:
                            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    @contextmanager
    def session(self) -> Iterator[Session]:
        sess = self.SessionLocal()
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()
