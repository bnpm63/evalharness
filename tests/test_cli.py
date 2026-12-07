"""Tests for the command line.

Typer ships a CliRunner that invokes the app in-process and captures stdout and the exit
code, so these run as fast as any other test -- no subprocess, no terminal. The exit code
is the part worth testing: it is how CI and shell scripts find out what happened without
parsing our output.
"""

import json

from typer.testing import CliRunner

from harness.cli import app

runner = CliRunner()


def test_list_shows_the_real_tasks():
    result = runner.invoke(app, ["list"])

    assert result.exit_code == 0
    assert "fix-off-by-one" in result.stdout
    assert "3 task(s)" in result.stdout


def test_list_on_a_missing_directory_exits_2():
    result = runner.invoke(app, ["list", "--tasks-dir", "nope"])

    assert result.exit_code == 2
    assert "does not exist" in result.output


def test_run_with_the_noop_agent_exits_1(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path),
                                 "--agent", "dummy", "--runs-root", str(runs_root)])

    assert result.exit_code == 1
    assert "FAIL failed" in result.stdout
    assert "dummy-noop" in result.stdout


def test_run_with_the_solve_agent_exits_0(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path),
                                 "--agent", "dummy-solve", "--runs-root", str(runs_root)])

    assert result.exit_code == 0
    assert "PASS passed" in result.stdout
    assert "3 passed" in result.stdout


def test_run_on_an_invalid_task_exits_2(tmp_path, runs_root):
    """Exit 2 for "I could not even start", distinct from exit 1 for "it did not pass"."""
    broken = tmp_path / "broken-task"
    broken.mkdir()

    result = runner.invoke(app, ["run", "--task", str(broken), "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "missing task.yaml" in result.output


def test_run_on_an_unknown_agent_fails_loudly(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path),
                                 "--agent", "gpt-9", "--runs-root", str(runs_root)])

    assert result.exit_code != 0
    assert isinstance(result.exception, ValueError)


def test_attempts_flag_runs_the_task_repeatedly(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "dummy",
                                 "--attempts", "3", "--runs-root", str(runs_root)])

    assert result.exit_code == 1
    assert "attempt 1:" in result.stdout and "attempt 3:" in result.stdout
    assert len(list(runs_root.iterdir())) == 3


def test_each_attempt_is_numbered_in_its_result_file(tiny_task, runs_root):
    runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "dummy",
                        "--attempts", "2", "--runs-root", str(runs_root)])

    attempts = sorted(
        json.loads((d / "result.json").read_text())["attempt"] for d in runs_root.iterdir()
    )

    assert attempts == [1, 2]
