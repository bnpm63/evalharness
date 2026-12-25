"""Phase 7: the results database.

THE RULE THAT SHAPES THIS FILE: `runs/<run_id>/result.json` stays the source of truth.
The database is an INDEX over those files, which can be thrown away and rebuilt at any
time with `harness db import`. Three reasons:

  - a run never fails because the database is down: results land on disk first, exactly
    as they did in Phases 1-6, and are synced afterwards
  - importing is idempotent (keyed by run_id), so syncing twice changes nothing
  - the schema can change without a migration tool: drop the tables, re-import

What the database adds over a folder of JSON is QUERIES: "pass rate per agent", "every
flagged run", "runs of batch X, newest first" become one indexed SQL statement instead of
opening thousands of files.

SQLAlchemy is an ORM (object-relational mapper): each class below is a table, each
attribute a column, and the same code runs against PostgreSQL in Docker Compose and
SQLite in the tests. Only portable types are used (JSON, Text, DateTime) for that reason.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import (
    JSON, Boolean, DateTime, Float, Integer, String, Text, create_engine, func, select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, deferred, mapped_column

from harness.integrity import is_blocking
from harness.results import HARNESS_ERROR, PASSED

DATABASE_URL_ENV = "HARNESS_DATABASE_URL"
# What docker-compose.yml starts. Dev-only credentials, bound to localhost.
COMPOSE_URL = "postgresql+psycopg://harness:harness@localhost:5432/harness"


class Base(DeclarativeBase):
    pass


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    difficulty: Mapped[str] = mapped_column(String(20))
    timeout_seconds: Mapped[int] = mapped_column(Integer)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    prompt: Mapped[str] = mapped_column(Text)


class RunRow(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # index=True on the columns the API filters and groups by. An index is a sorted
    # lookup structure the database keeps beside the table, so "WHERE agent_name = 'codex'"
    # jumps to the matching rows instead of scanning every row.
    task_id: Mapped[str] = mapped_column(String(100), index=True)
    agent_name: Mapped[str] = mapped_column(String(100), index=True)
    model: Mapped[Optional[str]] = mapped_column(String(100), index=True)
    status: Mapped[str] = mapped_column(String(20), index=True)
    # Stored, not recomputed in SQL: "passed" depends on the flags' severities, which
    # live inside a JSON list -- awkward to query portably. Python computes it once, on
    # import, with the same code the runner uses.
    passed: Mapped[bool] = mapped_column(Boolean, index=True)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)   # tests passed, a blocking flag voided it
    flag_count: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    sandbox: Mapped[str] = mapped_column(String(30))
    batch_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    retries: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    agent_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    grade_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    pytest_exit_code: Mapped[Optional[int]] = mapped_column(Integer)
    test_counts: Mapped[dict] = mapped_column(JSON, default=dict)
    cost_usd: Mapped[Optional[float]] = mapped_column(Float)
    error: Mapped[Optional[str]] = mapped_column(Text)
    flags: Mapped[list] = mapped_column(JSON, default=list)
    # deferred(): not loaded unless asked for. A list of 500 runs should not drag 500
    # agent transcripts out of the database with it.
    agent_log: Mapped[str] = deferred(mapped_column(Text, default=""))
    test_output: Mapped[str] = deferred(mapped_column(Text, default=""))


def database_url(url: Optional[str] = None) -> str:
    """Explicit argument, then $HARNESS_DATABASE_URL (also read from .env), then the
    Compose Postgres."""
    if url:
        return url
    from harness.env import get_secret
    return get_secret(DATABASE_URL_ENV) or COMPOSE_URL


def make_engine(url: Optional[str] = None):
    """An engine is SQLAlchemy's connection pool plus dialect for one database."""
    url = database_url(url)
    kwargs = {}
    if url.startswith("sqlite"):
        # The API serves requests on worker threads; SQLite connections refuse to cross
        # threads unless told it is fine (each request still gets its own session).
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            # An in-memory SQLite database exists per CONNECTION, so a request on another
            # thread opening a fresh connection would see an empty database. StaticPool
            # makes every checkout reuse one connection. Tests only.
            from sqlalchemy.pool import StaticPool
            kwargs["poolclass"] = StaticPool
    else:
        # Check a pooled connection is alive before using it, so a Postgres restart
        # costs one reconnect rather than a 500 error.
        kwargs["pool_pre_ping"] = True
    return create_engine(url, **kwargs)


def init_db(engine) -> None:
    """Create any missing tables. No migration tool (that would be Alembic, another
    library): the database is rebuildable from runs/, so a schema change is a re-import."""
    Base.metadata.create_all(engine)


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def row_from_result(data: dict, agent_log: str = "", test_output: str = "") -> RunRow:
    """result.json dict -> RunRow. `passed` is recomputed from status + flags rather
    than trusted from the file, so old files and new ones are judged by the same rule."""
    flags = data.get("flags") or []
    status = data["status"]
    passed = status == PASSED and not any(is_blocking(f) for f in flags)
    return RunRow(
        run_id=data["run_id"], task_id=data["task_id"], agent_name=data["agent_name"],
        model=data.get("model"), status=status, passed=passed,
        blocked=status == PASSED and not passed, flag_count=len(flags),
        attempt=data.get("attempt", 1), sandbox=data.get("sandbox", "local"),
        batch_id=data.get("batch_id"), retries=data.get("retries", 0),
        started_at=_parse_time(data.get("started_at")), finished_at=_parse_time(data.get("finished_at")),
        duration_seconds=data.get("duration_seconds") or 0.0,
        agent_seconds=data.get("agent_seconds") or 0.0, grade_seconds=data.get("grade_seconds") or 0.0,
        pytest_exit_code=data.get("pytest_exit_code"), test_counts=data.get("test_counts") or {},
        cost_usd=data.get("cost_usd"), error=data.get("error"), flags=flags,
        agent_log=agent_log, test_output=test_output,
    )


class ImportReport:
    def __init__(self):
        self.imported = 0
        self.skipped = []   # (path, reason)

    def __repr__(self):
        return "ImportReport(imported={}, skipped={})".format(self.imported, len(self.skipped))


def import_runs(engine, runs_root, run_ids=None) -> ImportReport:
    """Upsert every runs/<id>/result.json into the database.

    UPSERT = insert the row, or update it if the primary key already exists. Done here
    with session.merge(), which works the same on Postgres and SQLite. Keyed on run_id,
    so a retried run (same run_id, Phase 5) replaces its old row instead of adding a
    second one -- the same idempotency guarantee the files already had.
    """
    report = ImportReport()
    root = Path(runs_root)
    if not root.is_dir():
        return report
    if run_ids is None:
        paths = sorted(root.glob("*/result.json"))
    else:
        paths = [root / run_id / "result.json" for run_id in run_ids if (root / run_id / "result.json").is_file()]
    with Session(engine) as session:
        for path in paths:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                log = _read_optional(path.parent / (data.get("agent_log_path") or "agent.log"))
                output = _read_optional(path.parent / (data.get("test_output_path") or "test_output.txt"))
                session.merge(row_from_result(data, log, output))
                report.imported += 1
            except (ValueError, KeyError, TypeError) as exc:
                # One corrupt file (a run killed mid-write) must not block the rest.
                report.skipped.append((str(path), "{}: {}".format(type(exc).__name__, exc)))
        session.commit()
    return report


def import_tasks(engine, tasks) -> int:
    with Session(engine) as session:
        for task in tasks:
            session.merge(TaskRow(id=task.id, title=task.title, difficulty=task.difficulty,
                                  timeout_seconds=task.timeout_seconds, tags=list(task.tags),
                                  prompt=task.prompt))
        session.commit()
    return len(tasks)


def sync_if_configured(runs_root, run_ids) -> Optional[str]:
    """After `run`/`batch`: if $HARNESS_DATABASE_URL is set, import the new runs.

    Returns a one-line message for the CLI, or None when no database is configured. Never
    raises: the result files are already on disk, so a database that is down loses
    nothing -- `harness db import` later catches up.
    """
    from harness.env import get_secret
    if not get_secret(DATABASE_URL_ENV):
        return None
    try:
        engine = make_engine()
        init_db(engine)
        report = import_runs(engine, runs_root, run_ids)
        engine.dispose()
        return "database: recorded {} run(s)".format(report.imported)
    except Exception as exc:   # noqa: BLE001 -- any DB failure is reported, never fatal
        return "database: not updated ({}); run `harness db import` later".format(type(exc).__name__)


def _read_optional(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def count_runs(engine) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(RunRow))
