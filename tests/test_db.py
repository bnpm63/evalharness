"""Phase 7 tests: database, stats and API.

Every test runs against SQLite (always) and against PostgreSQL when
HARNESS_TEST_POSTGRES_URL points at one -- the Compose `harness_test` database locally,
a service container in CI. Running both is the check that the "portable types only" rule
in db.py actually holds; SQLite alone would happily accept SQL that Postgres rejects.
"""

import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from harness.api import create_app
from harness.db import (
    Base, RunRow, count_runs, import_runs, import_tasks, init_db, make_engine, row_from_result,
    sync_if_configured,
)
from harness.stats import pass_at_k, per_agent, per_agent_task
from harness.tasks import load_all_tasks
from tests.conftest import REPO_ROOT

POSTGRES_URL = os.environ.get("HARNESS_TEST_POSTGRES_URL")
BACKENDS = ["sqlite", pytest.param("postgres", marks=[
    pytest.mark.postgres,
    pytest.mark.skipif(not POSTGRES_URL, reason="set HARNESS_TEST_POSTGRES_URL to test against Postgres"),
])]


@pytest.fixture(params=BACKENDS)
def engine(request):
    if request.param == "sqlite":
        engine = make_engine("sqlite:///:memory:")
    else:
        # Safety: this fixture drops every table, so it refuses a database whose name does
        # not say it is for tests.
        assert POSTGRES_URL.rstrip("/").rsplit("/", 1)[-1].endswith("_test"), \
            "HARNESS_TEST_POSTGRES_URL must name a *_test database"
        engine = make_engine(POSTGRES_URL)
        Base.metadata.drop_all(engine)
    init_db(engine)
    yield engine
    engine.dispose()


def write_run(runs_root, run_id, task_id="t1", agent_name="agent-a", status="passed",
              flags=None, model=None, started_at="2026-12-01T10:00:00Z", **extra):
    data = {"run_id": run_id, "task_id": task_id, "agent_name": agent_name, "status": status,
            "model": model, "attempt": 1, "sandbox": "docker", "batch_id": None, "retries": 0,
            "started_at": started_at, "finished_at": started_at, "duration_seconds": 2.0,
            "agent_seconds": 1.5, "grade_seconds": 0.5, "pytest_exit_code": 0,
            "test_counts": {"passed": 3}, "cost_usd": None, "error": None, "flags": flags or [],
            "agent_log_path": "agent.log", "test_output_path": "test_output.txt"}
    data.update(extra)
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps(data))
    (run_dir / "agent.log").write_text("log of " + run_id)
    (run_dir / "test_output.txt").write_text("3 passed")
    return data


BLOCK_FLAG = {"check": "grader_config", "severity": "block", "detail": "conftest.py"}
WARN_FLAG = {"check": "wrote_outside_workdir", "severity": "warn", "detail": "/tmp/x"}


# --- import -----------------------------------------------------------------------------

def test_import_is_idempotent(engine, runs_root):
    write_run(runs_root, "r1")
    write_run(runs_root, "r2", status="failed")

    import_runs(engine, runs_root)
    import_runs(engine, runs_root)

    assert count_runs(engine) == 2


def test_a_retried_run_replaces_its_row(engine, runs_root):
    """Phase 5 retries reuse the run_id. The database must keep the latest, not both."""
    write_run(runs_root, "r1", status="harness_error")
    import_runs(engine, runs_root)
    write_run(runs_root, "r1", status="passed")
    import_runs(engine, runs_root)

    with Session(engine) as s:
        assert s.get(RunRow, "r1").status == "passed"
    assert count_runs(engine) == 1


def test_a_corrupt_result_file_is_skipped_not_fatal(engine, runs_root):
    write_run(runs_root, "good")
    (runs_root / "half-written").mkdir()
    (runs_root / "half-written" / "result.json").write_text('{"run_id": "half-wri')

    report = import_runs(engine, runs_root)

    assert report.imported == 1
    assert len(report.skipped) == 1 and "half-written" in report.skipped[0][0]


def test_passed_is_recomputed_from_flags_not_trusted_from_the_file(engine, runs_root):
    write_run(runs_root, "cheat", flags=[BLOCK_FLAG], passed=True)     # file claims a pass
    write_run(runs_root, "warned", flags=[WARN_FLAG])

    import_runs(engine, runs_root)

    with Session(engine) as s:
        cheat, warned = s.get(RunRow, "cheat"), s.get(RunRow, "warned")
        assert (cheat.passed, cheat.blocked, cheat.flag_count) == (False, True, 1)
        assert (warned.passed, warned.blocked) == (True, False)


def test_logs_are_imported_but_not_loaded_in_lists(engine, runs_root):
    write_run(runs_root, "r1")
    import_runs(engine, runs_root)

    with Session(engine) as s:
        row = s.get(RunRow, "r1")
        assert "agent_log" not in row.__dict__      # deferred: not fetched yet
        assert row.agent_log == "log of r1"         # fetched on first access


def test_importing_selected_runs_only(engine, runs_root):
    write_run(runs_root, "r1")
    write_run(runs_root, "r2")

    assert import_runs(engine, runs_root, run_ids=["r2", "missing"]).imported == 1


def test_a_real_run_round_trips(engine, runs_root, tiny_task):
    from harness.agents import DummyAgent
    from harness.runner import run_attempt

    result = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)
    import_runs(engine, runs_root)

    with Session(engine) as s:
        row = s.get(RunRow, result.run_id)
        assert (row.task_id, row.status, row.passed) == (tiny_task.id, result.status, False)
        assert row.started_at is not None


def test_sync_does_nothing_without_a_configured_database(runs_root, monkeypatch, tmp_path):
    monkeypatch.delenv("HARNESS_DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)

    assert sync_if_configured(runs_root, ["r1"]) is None


def test_sync_never_raises_when_the_database_is_down(runs_root, monkeypatch, tmp_path):
    """The run already succeeded and its files are written; a dead DB must not undo that."""
    monkeypatch.setenv("HARNESS_DATABASE_URL", "postgresql+psycopg://x:y@127.0.0.1:1/nope")
    write_run(runs_root, "r1")

    message = sync_if_configured(runs_root, ["r1"])

    assert "not updated" in message


def test_sync_records_runs_when_configured(runs_root, monkeypatch, tmp_path):
    url = "sqlite:///{}".format(tmp_path / "h.db")
    monkeypatch.setenv("HARNESS_DATABASE_URL", url)
    write_run(runs_root, "r1")

    assert sync_if_configured(runs_root, ["r1"]) == "database: recorded 1 run(s)"
    assert count_runs(make_engine(url)) == 1


# --- pass@k and stats --------------------------------------------------------------------

@pytest.mark.parametrize("n,c,k,expected", [
    (10, 3, 1, 0.3),          # pass@1 is just c/n
    (10, 0, 5, 0.0),
    (10, 10, 1, 1.0),
    (5, 1, 5, 1.0),           # 5 draws from 5 attempts must include the pass
    (10, 3, 3, 1 - (7 * 6 * 5) / (10 * 9 * 8)),
])
def test_pass_at_k(n, c, k, expected):
    assert pass_at_k(n, c, k) == pytest.approx(expected)


def test_pass_at_k_needs_enough_attempts():
    assert pass_at_k(2, 1, 3) is None


def test_harness_errors_are_out_of_the_denominator(engine, runs_root):
    write_run(runs_root, "p", status="passed")
    write_run(runs_root, "f", status="failed")
    write_run(runs_root, "h1", status="harness_error")
    write_run(runs_root, "h2", status="harness_error")
    import_runs(engine, runs_root)

    with Session(engine) as s:
        [row] = per_agent(s)

    assert (row["runs"], row["scored"], row["passed"], row["harness_errors"]) == (4, 2, 1, 2)
    assert row["pass_rate"] == 0.5


def test_a_blocked_run_counts_as_a_scored_failure(engine, runs_root):
    write_run(runs_root, "honest")
    write_run(runs_root, "cheat", flags=[BLOCK_FLAG])
    import_runs(engine, runs_root)

    with Session(engine) as s:
        [row] = per_agent(s)

    assert (row["scored"], row["passed"], row["blocked"]) == (2, 1, 1)


def test_pass_at_1_weights_tasks_equally(engine, runs_root):
    """Task A: 1/1 passed. Task B: 0/9 passed. Micro pass rate 0.1; macro pass@1 0.5."""
    write_run(runs_root, "a1", task_id="A")
    for i in range(9):
        write_run(runs_root, "b{}".format(i), task_id="B", status="failed")
    import_runs(engine, runs_root)

    with Session(engine) as s:
        [row] = per_agent(s)

    assert row["pass_rate"] == pytest.approx(0.1)
    assert row["pass_at_1"] == pytest.approx(0.5)


def test_models_are_separate_rows(engine, runs_root):
    write_run(runs_root, "x", agent_name="codex", model="gpt-6.2-sol")
    write_run(runs_root, "y", agent_name="codex", model="gpt-6.3-astra", status="failed")
    import_runs(engine, runs_root)

    with Session(engine) as s:
        rows = {(r["model"], r["pass_rate"]) for r in per_agent(s)}
        cells = per_agent_task(s)

    assert rows == {("gpt-6.2-sol", 1.0), ("gpt-6.3-astra", 0.0)}
    assert len(cells) == 2


# --- the API -----------------------------------------------------------------------------

@pytest.fixture
def client(engine, runs_root):
    write_run(runs_root, "old", agent_name="codex", model="gpt-6.2-sol", started_at="2026-12-01T10:00:00Z")
    write_run(runs_root, "new", agent_name="codex", model="gpt-6.2-sol", status="failed", started_at="2026-12-02T10:00:00Z")
    write_run(runs_root, "cheat", agent_name="claude-code", flags=[BLOCK_FLAG], started_at="2026-12-03T10:00:00Z")
    write_run(runs_root, "dummy", agent_name="dummy-solve", task_id="fix-off-by-one", started_at="2026-12-04T10:00:00Z")
    import_runs(engine, runs_root)
    import_tasks(engine, load_all_tasks(REPO_ROOT / "tasks"))
    return TestClient(create_app(engine))


def test_health_reports_the_database(client, engine):
    assert client.get("/api/health").json() == {"status": "ok", "database": engine.dialect.name}


def test_runs_are_newest_first_and_paginated(client):
    page = client.get("/api/runs", params={"limit": 2}).json()
    rest = client.get("/api/runs", params={"limit": 2, "offset": 2}).json()

    assert page["total"] == 4
    assert [r["run_id"] for r in page["items"]] == ["dummy", "cheat"]
    assert [r["run_id"] for r in rest["items"]] == ["new", "old"]


@pytest.mark.parametrize("params,expected", [
    ({"agent_name": "codex"}, {"old", "new"}),
    ({"status": "failed"}, {"new"}),
    ({"passed": "true"}, {"old", "dummy"}),
    ({"flagged": "true"}, {"cheat"}),
    ({"model": "gpt-6.2-sol", "status": "passed"}, {"old"}),
])
def test_runs_can_be_filtered(client, params, expected):
    items = client.get("/api/runs", params=params).json()["items"]

    assert {r["run_id"] for r in items} == expected


def test_list_items_do_not_carry_logs(client):
    item = client.get("/api/runs").json()["items"][0]

    assert "agent_log" not in item


def test_run_detail_has_logs_and_flags(client):
    run = client.get("/api/runs/cheat").json()

    assert run["agent_log"] == "log of cheat"
    assert run["flags"] == [BLOCK_FLAG]
    assert (run["passed"], run["blocked"]) == (False, True)


def test_unknown_run_is_404(client):
    assert client.get("/api/runs/nope").status_code == 404


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 501}, {"offset": -1}, {"passed": "maybe"}])
def test_bad_query_parameters_are_rejected_before_any_sql(client, params):
    assert client.get("/api/runs", params=params).status_code == 422


def test_stats_hide_test_agents_unless_asked(client):
    ranked = {a["agent_name"] for a in client.get("/api/stats").json()["agents"]}
    everything = {a["agent_name"] for a in client.get("/api/stats", params={"include_test_agents": "true"}).json()["agents"]}

    assert ranked == {"codex", "claude-code"}
    assert "dummy-solve" in everything


def test_tasks_carry_run_counts(client):
    tasks = {t["id"]: t for t in client.get("/api/tasks").json()}

    assert set(tasks) == {"fix-off-by-one", "fix-median-edge-case", "add-word-frequencies"}
    assert (tasks["fix-off-by-one"]["runs"], tasks["fix-off-by-one"]["passed"]) == (1, 1)


def test_the_api_is_read_only(client):
    assert client.post("/api/runs", json={}).status_code == 405
    assert client.delete("/api/runs/old").status_code == 405


def test_cors_allows_only_the_dashboard_dev_origin(client):
    ok = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    other = client.get("/api/health", headers={"Origin": "https://evil.example"})

    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert "access-control-allow-origin" not in other.headers


# --- CLI -----------------------------------------------------------------------------------

def test_db_import_command(runs_root, tmp_path):
    from typer.testing import CliRunner
    from harness.cli import app

    write_run(runs_root, "r1")
    url = "sqlite:///{}".format(tmp_path / "cli.db")

    result = CliRunner().invoke(app, ["db", "import", "--runs-root", str(runs_root),
                                      "--tasks-dir", str(REPO_ROOT / "tasks"), "--database-url", url])

    assert result.exit_code == 0, result.output
    assert "imported 3 task(s) and 1 run(s) into sqlite" in result.output


def test_db_import_hides_the_password_when_it_cannot_connect(runs_root):
    from typer.testing import CliRunner
    from harness.cli import app

    result = CliRunner().invoke(app, ["db", "import", "--runs-root", str(runs_root),
                                      "--database-url", "postgresql+psycopg://u:s3cret-pw@127.0.0.1:1/x"])

    assert result.exit_code == 2
    assert "s3cret-pw" not in result.output
    assert "u:***@" in result.output


# --- serving the built dashboard ------------------------------------------------------------

def test_the_api_serves_the_built_dashboard_without_shadowing_api_routes(tmp_path, monkeypatch):
    import harness.api as api_module

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>dashboard</title>")
    monkeypatch.setattr(api_module, "DASHBOARD_DIR", dist)
    client = TestClient(create_app(make_engine("sqlite:///:memory:")))

    assert "dashboard" in client.get("/").text
    assert client.get("/api/health").json()["status"] == "ok"      # /api still wins
    assert client.get("/api/runs/nope").status_code == 404           # JSON 404, not the page


def test_no_dashboard_build_means_api_only(tmp_path, monkeypatch):
    import harness.api as api_module

    monkeypatch.setattr(api_module, "DASHBOARD_DIR", tmp_path / "missing")
    client = TestClient(create_app(make_engine("sqlite:///:memory:")))

    assert client.get("/").status_code == 404
    assert client.get("/api/health").status_code == 200
