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

from harness.agents import build_agent
from harness.results import PASSED
from harness.runner import DEFAULT_RUNS_ROOT, run_attempt
from harness.tasks import TaskValidationError, load_all_tasks, load_task

app = typer.Typer(add_completion=False, help="Run coding tasks against AI agents and grade them.")

TICK = "PASS"
CROSS = "FAIL"


@app.command()
def run(
    task: Path = typer.Option(..., "--task", help="Path to a task folder."),
    agent: str = typer.Option("dummy", "--agent", help="dummy | dummy-solve | claude-code"),
    attempts: int = typer.Option(1, "--attempts", min=1, help="Run the task this many times."),
    runs_root: Path = typer.Option(DEFAULT_RUNS_ROOT, "--runs-root", help="Where to write results."),
    keep_workdir: bool = typer.Option(False, "--keep-workdir", help="Leave the temp dir for inspection."),
):
    """Run one task against one agent."""
    loaded = _load_one(task)
    built = build_agent(agent, task=loaded)

    typer.echo("task  {}  ({}, timeout {}s)".format(loaded.id, loaded.difficulty, loaded.timeout_seconds))
    typer.echo("agent {}".format(built.name))
    typer.echo("")

    failures = 0
    for attempt in range(1, attempts + 1):
        result = run_attempt(loaded, built, runs_root=runs_root, attempt=attempt, keep_workdir=keep_workdir)
        _print_result(result, attempt if attempts > 1 else None)
        if not result.passed:
            failures += 1

    # A non-zero exit code means "something I ran did not pass", which is what makes this
    # command usable from CI and from a shell script without parsing our output.
    raise typer.Exit(code=1 if failures else 0)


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


def _load_one(path: Path):
    try:
        return load_task(path)
    except TaskValidationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2)


def _print_result(result, attempt=None):
    label = "{} {}".format(CROSS if not result.passed else TICK, result.status)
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
    if result.flags:
        typer.echo("  FLAGS     " + ", ".join(result.flags))
    if result.error:
        typer.echo("  error     {}".format(result.error))
    typer.echo("  result    runs/{}/result.json".format(result.run_id))
    typer.echo("")


if __name__ == "__main__":
    app()
