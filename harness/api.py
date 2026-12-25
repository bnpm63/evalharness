"""Phase 7: the REST API over the results database.

REST: resources at URLs (/api/runs, /api/runs/<id>), read with HTTP GET, returned as
JSON. Read-only on purpose: results are produced by the harness CLI and imported, never
written through the web. That removes a whole class of problems (auth, validation of
writes, two writers racing) that a dashboard does not need.

Endpoints
    GET /api/health              is the API up, and can it reach the database?
    GET /api/runs                list, newest first, filterable, paginated
    GET /api/runs/{run_id}       one run, including its logs
    GET /api/tasks               tasks with attempt and pass counts
    GET /api/stats               leaderboard per agent+model, and the agent x task grid

FastAPI builds the request handling from type hints: `limit: int = Query(50, le=500)`
both documents the parameter and rejects `?limit=abc` or `?limit=100000` with a 422
before my code runs. Interactive docs are generated at /docs.
"""

import os
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from harness import stats
from harness.db import RunRow, TaskRow, init_db, make_engine
from harness.results import HARNESS_ERROR

# The built dashboard. In the repo it is dashboard/dist; in the API image the package is
# installed into site-packages, so the Dockerfile points this at where it copied the files.
DASHBOARD_DIR = Path(os.environ.get("HARNESS_DASHBOARD_DIR")
                     or Path(__file__).resolve().parents[1] / "dashboard" / "dist")


# --- response shapes ------------------------------------------------------------------
# Declared once, they validate what goes out and appear in /docs for whoever consumes
# the API -- here, the TypeScript types in dashboard/src/api.ts mirror these.

class RunSummary(BaseModel):
    run_id: str
    task_id: str
    agent_name: str
    model: Optional[str]
    status: str
    passed: bool
    blocked: bool
    flag_count: int
    attempt: int
    sandbox: str
    batch_id: Optional[str]
    retries: int
    started_at: Optional[str]
    duration_seconds: float
    agent_seconds: float
    cost_usd: Optional[float]
    test_counts: Dict[str, int]


class RunDetail(RunSummary):
    finished_at: Optional[str]
    grade_seconds: float
    pytest_exit_code: Optional[int]
    error: Optional[str]
    flags: list
    agent_log: str
    test_output: str


class RunPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: List[RunSummary]


class TaskSummary(BaseModel):
    id: str
    title: str
    difficulty: str
    timeout_seconds: int
    tags: List[str]
    prompt: str
    runs: int
    scored: int
    passed: int


class AgentStats(BaseModel):
    agent_name: str
    model: Optional[str]
    runs: int
    scored: int
    passed: int
    blocked: int
    flagged: int
    harness_errors: int
    pass_rate: Optional[float]
    pass_at_1: Optional[float]
    pass_at_k: Optional[float]
    tasks: int
    total_cost_usd: Optional[float]
    avg_agent_seconds: Optional[float]


class Cell(BaseModel):
    agent_name: str
    model: Optional[str]
    task_id: str
    n: int
    c: int
    pass_at_1: Optional[float]


class Stats(BaseModel):
    k: int
    agents: List[AgentStats]
    cells: List[Cell]


def _iso(value) -> Optional[str]:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def _summary(row: RunRow) -> dict:
    return {
        "run_id": row.run_id, "task_id": row.task_id, "agent_name": row.agent_name,
        "model": row.model, "status": row.status, "passed": row.passed, "blocked": row.blocked,
        "flag_count": row.flag_count, "attempt": row.attempt, "sandbox": row.sandbox,
        "batch_id": row.batch_id, "retries": row.retries, "started_at": _iso(row.started_at),
        "duration_seconds": row.duration_seconds, "agent_seconds": row.agent_seconds,
        "cost_usd": row.cost_usd, "test_counts": row.test_counts or {},
    }


def create_app(engine=None) -> FastAPI:
    """An app factory: tests pass in a throwaway SQLite engine, production uses
    $HARNESS_DATABASE_URL. Nothing global, so tests cannot leak state into each other."""
    engine = engine or make_engine()
    init_db(engine)
    app = FastAPI(title="Coding Agent Eval Harness", version="0.1.0")

    # The Vite dev server runs on another port (5173), and browsers block a page from
    # reading responses from a different origin unless the server allows it: CORS. Only
    # the local dev origins, and only GET -- this API never accepts writes.
    app.add_middleware(CORSMiddleware, allow_methods=["GET"],
                       allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"])

    def session():
        """A dependency: FastAPI calls this per request, hands the session to the
        handler, and runs the code after `yield` when the request ends -- so every
        session is closed even if the handler raises."""
        with Session(engine) as s:
            yield s

    @app.get("/api/health")
    def health(db: Session = Depends(session)):
        db.execute(text("SELECT 1"))
        return {"status": "ok", "database": engine.dialect.name}

    @app.get("/api/runs", response_model=RunPage)
    def list_runs(
        db: Session = Depends(session),
        task_id: Optional[str] = None,
        agent_name: Optional[str] = None,
        model: Optional[str] = None,
        status: Optional[str] = None,
        batch_id: Optional[str] = None,
        passed: Optional[bool] = None,
        flagged: Optional[bool] = None,
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        filters = []
        for column, value in ((RunRow.task_id, task_id), (RunRow.agent_name, agent_name),
                              (RunRow.model, model), (RunRow.status, status),
                              (RunRow.batch_id, batch_id), (RunRow.passed, passed)):
            if value is not None:
                filters.append(column == value)
        if flagged is not None:
            filters.append(RunRow.flag_count > 0 if flagged else RunRow.flag_count == 0)

        total = db.scalar(select(func.count()).select_from(RunRow).where(*filters))
        # Newest first; run_id breaks ties so pages are stable when timestamps collide.
        rows = db.scalars(select(RunRow).where(*filters)
                          .order_by(RunRow.started_at.desc(), RunRow.run_id)
                          .limit(limit).offset(offset)).all()
        return {"total": total, "limit": limit, "offset": offset, "items": [_summary(r) for r in rows]}

    @app.get("/api/runs/{run_id}", response_model=RunDetail)
    def get_run(run_id: str, db: Session = Depends(session)):
        row = db.get(RunRow, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="no run {}".format(run_id))
        return {**_summary(row), "finished_at": _iso(row.finished_at), "grade_seconds": row.grade_seconds,
                "pytest_exit_code": row.pytest_exit_code, "error": row.error, "flags": row.flags or [],
                "agent_log": row.agent_log or "", "test_output": row.test_output or ""}

    @app.get("/api/tasks", response_model=List[TaskSummary])
    def list_tasks(db: Session = Depends(session)):
        counts = {
            t: (n, int(s or 0), int(p or 0))
            for t, n, s, p in db.execute(
                select(RunRow.task_id, func.count(),
                       func.sum(case((RunRow.status != HARNESS_ERROR, 1), else_=0)),
                       func.sum(case((RunRow.passed, 1), else_=0)))
                .group_by(RunRow.task_id))
        }
        out = []
        for task in db.scalars(select(TaskRow).order_by(TaskRow.id)):
            n, scored, passed = counts.get(task.id, (0, 0, 0))
            out.append({"id": task.id, "title": task.title, "difficulty": task.difficulty,
                        "timeout_seconds": task.timeout_seconds, "tags": task.tags or [],
                        "prompt": task.prompt, "runs": n, "scored": scored, "passed": passed})
        return out

    @app.get("/api/stats", response_model=Stats)
    def get_stats(
        db: Session = Depends(session),
        k: int = Query(3, ge=1, le=100),
        include_test_agents: bool = Query(False, description="include dummy-* and cheat-* agents"),
    ):
        filters = []
        if not include_test_agents:
            # The dummy and cheating agents exist to test the harness, not to be ranked.
            filters = [~RunRow.agent_name.like("dummy%"), ~RunRow.agent_name.like("cheat-%")]
        return {"k": k, "agents": stats.per_agent(db, k=k, filters=filters),
                "cells": stats.per_agent_task(db, filters=filters)}

    # The built dashboard, if there is one, served from the same origin as the API, so
    # production needs one process and one port and no CORS at all. Mounted last so the
    # /api routes above win.
    if DASHBOARD_DIR.is_dir():
        from fastapi.staticfiles import StaticFiles
        app.mount("/", StaticFiles(directory=str(DASHBOARD_DIR), html=True), name="dashboard")

    return app
