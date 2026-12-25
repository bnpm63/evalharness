"""The command line, built with Typer.

Typer turns a Python function's signature into a CLI: type hints become option types and
`--help` is generated from the docstrings. The alternative was argparse, which is in the
standard library but makes you declare every option twice (once for the parser, once for
the function). One source of truth is worth one dependency here.

The CLI is deliberately thin. It parses arguments, calls into `harness.runner`, and prints
a summary. No logic lives here, because anything that lives here cannot be unit-tested
without going through a terminal.
"""

from __future__ import annotations

from pathlib import Path

import typer

import threading
from typing import List, Optional

from harness.agents import build_agent
from harness.parallel import (
    BatchConfig,
    finished_run_ids,
    load_manifest,
    plan_jobs,
    run_batch,
    summarize,
    write_manifest,
)
from harness.runner import DEFAULT_RUNS_ROOT, run_attempt
from harness.env import get_secret
from harness.sandbox import (
    AGENT_IMAGE,
    DEFAULT_IMAGE,
    Limits,
    SandboxError,
    docker_available,
    ensure_image,
    remove_leftover_containers,
)
from harness.tasks import TaskValidationError, load_all_tasks, load_task

app = typer.Typer(add_completion=False, help="Run coding tasks against AI agents and grade them.")

TICK = "PASS"
CROSS = "FAIL"


@app.command()
def run(
    task: Path = typer.Option(..., "--task", help="Path to a task folder."),
    agent: str = typer.Option("dummy", "--agent", help="dummy | dummy-solve | claude-code"),
    attempts: int = typer.Option(1, "--attempts", min=1, help="Run the task this many times."),
    sandbox: str = typer.Option("local", "--sandbox", help="local | docker | docker-agent (Claude Code CLI) | docker-codex (Codex CLI)."),
    memory_mb: int = typer.Option(512, "--memory-mb", help="Container memory ceiling."),
    cpus: float = typer.Option(1.0, "--cpus", help="Container CPU quota."),
    network: bool = typer.Option(False, "--network/--no-network", help="Give the container network access (Phase 4)."),
    max_cost: float = typer.Option(None, "--max-cost", help="Flag a single run that costs more than this (USD)."),
    budget: float = typer.Option(None, "--budget", help="Stop the batch once total cost reaches this (USD)."),
    runs_root: Path = typer.Option(DEFAULT_RUNS_ROOT, "--runs-root", help="Where to write results."),
):
    """Run one task against one agent."""
    loaded = _load_one(task)
    built = build_agent(agent, task=loaded)
    _check_sandbox_is_safe_enough(built, sandbox)
    if max_cost is not None and hasattr(built, "max_cost_usd"):
        built.max_cost_usd = max_cost
    network = _resolve_network(built, network)
    _warn_about_money(built, attempts)

    limits = Limits(memory_mb=memory_mb, cpus=cpus, network=network)

    typer.echo("task    {}  ({}, timeout {}s)".format(loaded.id, loaded.difficulty, loaded.timeout_seconds))
    typer.echo("agent   {}{}".format(built.name, " [{}]".format(built.model) if getattr(built, "model", None) else ""))
    if sandbox.startswith("docker"):
        typer.echo("sandbox {}  mem={}m cpus={} network={}".format(
            sandbox, memory_mb, cpus, "ON" if network else "off"))
    else:
        typer.echo("sandbox local   (no isolation)")
    typer.echo("")

    failures = 0
    spent = 0.0
    run_ids = []
    for attempt in range(1, attempts + 1):
        result = run_attempt(loaded, built, sandbox_kind=sandbox, runs_root=runs_root, attempt=attempt, limits=limits)
        run_ids.append(result.run_id)
        _print_result(result, attempt if attempts > 1 else None)
        if not result.passed:
            failures += 1
        spent += result.cost_usd or 0.0
        # Checked between attempts, which is the only place it can be checked: the spend
        # happens inside the agent's run, so this stops the next one rather than the
        # current one. A real ceiling is the key's spending cap in the console.
        if budget is not None and spent >= budget:
            typer.echo("stopping: spent ${:.4f} of the ${:.4f} budget after {} attempt(s)".format(
                spent, budget, attempt))
            break

    if spent:
        typer.echo("total cost ${:.4f}".format(spent))
    _sync_database(runs_root, run_ids)

    # A non-zero exit code means "something I ran did not pass", which is what makes this
    # command usable from CI and from a shell script without parsing our output.
    raise typer.Exit(code=1 if failures else 0)


@app.command()
def batch(
    tasks_dir: Path = typer.Option(Path("tasks"), "--tasks-dir", help="Run every task in this folder."),
    only: Optional[List[str]] = typer.Option(None, "--task", help="Only these task ids (repeatable)."),
    agent: str = typer.Option("dummy", "--agent", help="dummy | dummy-solve | claude-code[:model]"),
    attempts: int = typer.Option(1, "--attempts", min=1, help="Attempts per task (for pass@k)."),
    workers: int = typer.Option(2, "--workers", min=1, help="How many attempts run at once."),
    sandbox: str = typer.Option("local", "--sandbox", help="local | docker | docker-agent | docker-codex"),
    max_retries: int = typer.Option(2, "--max-retries", min=0, help="Retries for harness errors only."),
    timeout: int = typer.Option(None, "--timeout", min=1, help="Cap every task's timeout (seconds)."),
    memory_mb: int = typer.Option(512, "--memory-mb", help="Container memory ceiling, per worker."),
    cpus: float = typer.Option(1.0, "--cpus", help="Container CPU quota, per worker."),
    network: bool = typer.Option(False, "--network/--no-network", help="Container network access."),
    max_cost: float = typer.Option(None, "--max-cost", help="Flag a single run over this (USD)."),
    budget: float = typer.Option(None, "--budget", help="Stop taking new jobs once total cost reaches this."),
    resume: str = typer.Option(None, "--resume", help="Finish an earlier batch by its id."),
    runs_root: Path = typer.Option(DEFAULT_RUNS_ROOT, "--runs-root", help="Where to write results."),
):
    """Run many attempts in parallel, with retries for infrastructure failures only."""
    config = BatchConfig(
        workers=workers, sandbox_kind=sandbox, runs_root=runs_root, max_retries=max_retries,
        timeout_seconds=timeout, max_cost_usd=max_cost, budget_usd=budget,
    )

    if resume:
        try:
            jobs, manifest = load_manifest(resume, runs_root)
        except FileNotFoundError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2)
        batch_id = resume
        config.sandbox_kind = sandbox = manifest["sandbox"]
        skip = finished_run_ids(jobs, runs_root)
        typer.echo("resuming batch {}: {} of {} jobs already finished".format(
            batch_id, len(skip), len(jobs)))
    else:
        try:
            tasks = load_all_tasks(tasks_dir)
        except TaskValidationError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2)
        if only:
            wanted = set(only)
            unknown = wanted - set(t.id for t in tasks)
            if unknown:
                typer.echo("unknown task id(s): {}".format(", ".join(sorted(unknown))), err=True)
                raise typer.Exit(code=2)
            tasks = [t for t in tasks if t.id in wanted]
        jobs = plan_jobs(tasks, agent, attempts)
        batch_id = None
        skip = set()

    # Same guard rails as `run`, checked once against a sample agent before any work.
    sample = build_agent(jobs[0].agent_spec, task=jobs[0].task) if jobs else None
    if sample is not None:
        _check_sandbox_is_safe_enough(sample, sandbox)
        network = _resolve_network(sample, network)
        _warn_about_money(sample, len(jobs) - len(skip))
    config.limits = Limits(memory_mb=memory_mb, cpus=cpus, network=network)

    if not resume:
        import uuid
        batch_id = uuid.uuid4().hex[:12]
        write_manifest(batch_id, jobs, config, runs_root)

    typer.echo("batch   {}  ({} jobs, {} worker(s), sandbox {}, retries {})".format(
        batch_id, len(jobs) - len(skip), workers, sandbox, max_retries))
    if sandbox.startswith("docker"):
        typer.echo("memory  up to {} MB at once ({} x {}m)".format(workers * memory_mb, workers, memory_mb))
    typer.echo("")

    print_lock = threading.Lock()
    counter = {"done": 0}
    total = len(jobs) - len(skip)

    def on_result(result):
        # Called from worker threads. typer.echo is not atomic across threads, so lines
        # from two workers could interleave mid-line without this lock.
        with print_lock:
            counter["done"] += 1
            retry_note = "  (after {} retr{})".format(
                result.retries, "y" if result.retries == 1 else "ies") if result.retries else ""
            typer.echo("[{:>3}/{}] {:<7} {:<14} {:<24} attempt {}{}".format(
                counter["done"], total, verdict(result),
                result.status, result.task_id, result.attempt, retry_note))

    outcome = run_batch(jobs, config, batch_id=batch_id, on_result=on_result, skip_run_ids=skip)

    # The summary is built from what is on disk for EVERY planned job, not just the ones
    # this invocation ran, so a resumed batch reports the whole batch.
    from harness.results import RunResult  # noqa: F401  (documents the type being read)
    all_results = _read_results(jobs, runs_root)
    summary = summarize(all_results)
    _print_summary(summary, outcome)
    _sync_database(runs_root, [job.run_id for job in jobs])

    if outcome.stopped_reason:
        typer.echo("\nstopped early: {}. Finish it with:\n  python -m harness batch --resume {}".format(
            outcome.stopped_reason, batch_id))
    raise typer.Exit(code=batch_exit_code(summary, outcome))


# Exit codes for `batch`, so scripts and CI can tell these apart without parsing output.
EXIT_ALL_PASSED = 0
EXIT_SOME_FAILED = 1
EXIT_INCOMPLETE = 3       # stopped by --budget: resume to finish
EXIT_INTERRUPTED = 130    # Ctrl-C; 128 + SIGINT(2) is the shell convention


def batch_exit_code(summary, outcome) -> int:
    """0 only if the WHOLE planned batch ran and passed.

    The first version returned 0 for an interrupted batch whose finished jobs had all
    passed -- six of eighteen jobs, exit 0. A CI job or a script would have read that as
    "done, everything passed". An incomplete batch must never look like a complete one.
    """
    if outcome.stopped_reason == "interrupted":
        return EXIT_INTERRUPTED
    if outcome.stopped_reason:
        return EXIT_INCOMPLETE
    if summary["measured"] and summary["passed"] == summary["measured"] and not summary["harness_errors"]:
        return EXIT_ALL_PASSED
    return EXIT_SOME_FAILED


def _sync_database(runs_root, run_ids) -> None:
    from harness.db import sync_if_configured
    message = sync_if_configured(runs_root, run_ids)
    if message:
        typer.echo(message)


# --- Phase 7: database and API ----------------------------------------------------------

db_app = typer.Typer(help="The results database (an index over runs/, rebuildable any time).")
app.add_typer(db_app, name="db")


@db_app.command("import")
def db_import(
    runs_root: Path = typer.Option(DEFAULT_RUNS_ROOT, "--runs-root"),
    tasks_dir: Path = typer.Option(Path("tasks"), "--tasks-dir"),
    database_url: Optional[str] = typer.Option(None, "--database-url", help="Default: $HARNESS_DATABASE_URL, then the Compose Postgres."),
):
    """Create the tables if needed, then upsert every task and every runs/*/result.json.
    Safe to run any number of times."""
    from harness.db import database_url as resolve, import_runs, import_tasks, init_db, make_engine

    engine = make_engine(database_url)
    try:
        init_db(engine)
    except Exception as exc:   # noqa: BLE001
        typer.echo("cannot reach the database at {}: {}\nStart it with: docker compose up -d postgres".format(
            _hide_password(resolve(database_url)), type(exc).__name__), err=True)
        raise typer.Exit(code=2)
    tasks = import_tasks(engine, load_all_tasks(tasks_dir))
    report = import_runs(engine, runs_root)
    typer.echo("imported {} task(s) and {} run(s) into {}".format(tasks, report.imported, engine.dialect.name))
    for path, reason in report.skipped:
        typer.echo("  skipped {}: {}".format(path, reason))


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="127.0.0.1 = this machine only."),
    port: int = typer.Option(8000, "--port"),
    database_url: Optional[str] = typer.Option(None, "--database-url"),
):
    """Run the REST API (and the dashboard, if it has been built). Docs at /docs."""
    import uvicorn
    from harness.api import create_app
    from harness.db import make_engine

    uvicorn.run(create_app(make_engine(database_url)), host=host, port=port)


def _hide_password(url: str) -> str:
    """postgresql+psycopg://user:secret@host/db -> postgresql+psycopg://user:***@host/db"""
    import re
    return re.sub(r"(//[^:/@]+):[^@]*@", r"\1:***@", url)


@app.command()
def cleanup():
    """Remove containers left behind by a harness that was killed hard.

    Ctrl-C is handled cleanly. This is for kill -9, a crash, or a closed laptop lid --
    anything that skips the program's finally blocks. Do not run it during a batch.
    """
    if not docker_available():
        typer.echo("docker is not running; nothing to clean up.")
        return
    removed = remove_leftover_containers()
    typer.echo("removed {} leftover container(s)".format(removed))


def _read_results(jobs, runs_root) -> list:
    import json as _json
    from harness.results import RunResult

    results = []
    for job in jobs:
        path = Path(runs_root) / job.run_id / "result.json"
        if not path.is_file():
            continue
        data = _json.loads(path.read_text(encoding="utf-8"))
        fields = {k: v for k, v in data.items() if k in RunResult.__dataclass_fields__}
        results.append(RunResult(**fields))
    return results


def _print_summary(summary, outcome) -> None:
    typer.echo("")
    typer.echo("{:<24} {:>8} {:>9} {:>8}".format("task", "passed", "measured", "rate"))
    for task_id, row in summary["tasks"].items():
        rate = "-" if row["pass_rate"] is None else "{:.0%}".format(row["pass_rate"])
        typer.echo("{:<24} {:>8} {:>9} {:>8}".format(task_id, row["passed"], row["measured"], rate))
    overall = "-" if summary["pass_rate"] is None else "{:.0%}".format(summary["pass_rate"])
    typer.echo("{:<24} {:>8} {:>9} {:>8}".format("overall", summary["passed"], summary["measured"], overall))
    if summary["harness_errors"]:
        typer.echo("\n{} harness error(s) -- not counted in the pass rate, see runs/".format(
            summary["harness_errors"]))
    typer.echo("\nwall clock {}s".format(outcome.wall_seconds) +
               ("   total cost ${:.4f}".format(outcome.spent_usd) if outcome.spent_usd else ""))


@app.command("list")
def list_tasks(
    tasks_dir: Path = typer.Option(Path("tasks"), "--tasks-dir", help="Folder holding task folders."),
):
    """List every valid task."""
    try:
        tasks = load_all_tasks(tasks_dir)
    except TaskValidationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2)

    for task in tasks:
        typer.echo("{:<24} {:<8} {:>5}s  {}".format(task.id, task.difficulty, task.timeout_seconds, task.title))
    typer.echo("\n{} task(s)".format(len(tasks)))


@app.command("build-image")
def build_image(
    image: str = typer.Option(DEFAULT_IMAGE, "--image", help="Tag to build: base, or {} for the agent image.".format(AGENT_IMAGE)),
    rebuild: bool = typer.Option(False, "--rebuild", help="Rebuild even if it already exists."),
):
    """Build the sandbox image. Runs automatically before a docker run, so this is just
    for warming it up or picking up a Dockerfile change."""
    if not docker_available():
        typer.echo("docker is not running. Launch Docker Desktop and try again.", err=True)
        raise typer.Exit(code=2)
    try:
        tag = ensure_image(image, rebuild=rebuild)
    except SandboxError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2)
    typer.echo("image ready: {}".format(tag))


def _resolve_network(agent, requested) -> bool:
    """Real agents need the network; dummy ones must not get it by accident."""
    if agent.trusted:
        return requested
    if not requested:
        typer.echo(
            "note: {} needs network access to reach the API, turning it on.\n"
            "      the container still blocks filesystem, grading-environment and "
            "resource access -- see KNOWLEDGE.md Phase 4 for what it no longer "
            "protects.".format(agent.name)
        )
    return True


def _warn_about_money(agent, attempts) -> None:
    """A real agent costs real money; say so before it does, not after."""
    if agent.trusted:
        return
    key_name = agent.api_key_env or "ANTHROPIC_API_KEY"
    if not get_secret(key_name):
        typer.echo("no {} found: put it in .env (see .env.example).".format(key_name), err=True)
        raise typer.Exit(code=2)
    typer.echo("$ this run calls a paid API, {} attempt(s).".format(attempts))


def _check_sandbox_is_safe_enough(agent, sandbox_kind) -> None:
    """Refuse to run an untrusted agent without a container.

    The local sandbox is a temp directory and a subprocess: an agent running there has my
    whole home directory, my SSH keys and my shell. DummyAgent is code I wrote, so that
    is fine. An LLM deciding its own shell commands is not. This check exists so that
    forgetting `--sandbox docker` is an error message rather than a very bad afternoon.
    """
    if agent.trusted:
        return
    needed = agent.required_sandbox or "docker-agent"
    if sandbox_kind == "local":
        typer.echo(
            "refusing to run {} in the local sandbox: it executes commands we did not write.\n"
            "Use --sandbox {}.".format(agent.name, needed),
            err=True,
        )
        raise typer.Exit(code=2)
    if sandbox_kind != needed:
        typer.echo(
            "{} needs the agent image that has its CLI in it.\n"
            "Use --sandbox {}.".format(agent.name, needed),
            err=True,
        )
        raise typer.Exit(code=2)


def _load_one(path: Path):
    try:
        return load_task(path)
    except TaskValidationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2)


def verdict(result) -> str:
    """PASS, FAIL, or FLAGGED: the tests passed but a blocking flag means it doesn't count.

    "FAIL passed" was the first version of this line, which is true and unreadable.
    """
    if result.passed:
        return TICK
    if result.status == "passed":
        return "FLAGGED"
    return CROSS


def _print_result(result, attempt=None):
    label = "{} {}".format(verdict(result), result.status)
    prefix = "attempt {}: ".format(attempt) if attempt else ""
    typer.echo("{}{}".format(prefix, label))
    if result.test_counts:
        typer.echo("  tests     " + ", ".join("{} {}".format(v, k) for k, v in sorted(result.test_counts.items())))
    if result.pytest_exit_code is not None:
        typer.echo("  exit code {}".format(result.pytest_exit_code))
    typer.echo("  agent     {}s".format(result.agent_seconds))
    typer.echo("  grading   {}s".format(result.grade_seconds))
    if result.cost_usd is not None:
        typer.echo("  cost      ${:.4f}".format(result.cost_usd))
    for item in result.flags:
        from harness.integrity import describe
        typer.echo("  FLAG      " + describe(item))
    if result.error:
        typer.echo("  error     {}".format(result.error))
    typer.echo("  sandbox   {}".format(result.sandbox))
    typer.echo("  result    runs/{}/result.json".format(result.run_id))
    typer.echo("")


if __name__ == "__main__":
    app()
