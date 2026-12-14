"""Tests for the command line.

Typer ships a CliRunner that invokes the app in-process and captures stdout and the exit
code, so these run as fast as any other test -- no subprocess, no terminal. The exit code
is the part worth testing: it is how CI and shell scripts find out what happened without
parsing our output.
"""

import json

from typer.testing import CliRunner

from harness.cli import app
from tests.conftest import needs_docker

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


# --- sandbox selection ----------------------------------------------------------------

def test_cli_refuses_an_untrusted_agent_in_the_local_sandbox(tiny_task, runs_root):
    """Forgetting --sandbox docker must be an error, not a very bad afternoon."""
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path),
                                 "--agent", "claude-code", "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "refusing to run claude-code in the local sandbox" in result.output


def test_cli_reports_which_sandbox_was_used(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "dummy",
                                 "--runs-root", str(runs_root)])

    assert "sandbox local   (no isolation)" in result.stdout
    assert "sandbox   local" in result.stdout


def test_cli_rejects_an_unknown_sandbox(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "dummy",
                                 "--sandbox", "vm", "--runs-root", str(runs_root)])

    assert result.exit_code != 0


@needs_docker
def test_cli_runs_a_task_in_docker(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "dummy-solve",
                                 "--sandbox", "docker", "--runs-root", str(runs_root)])

    assert result.exit_code == 0
    assert "PASS passed" in result.stdout
    assert "sandbox docker  mem=512m cpus=1.0 network=off" in result.stdout


@needs_docker
def test_build_image_command():
    result = runner.invoke(app, ["build-image"])

    assert result.exit_code == 0
    assert "image ready" in result.stdout


# --- the real agent's guard rails -----------------------------------------------------

def test_cli_sends_the_real_agent_to_the_agent_image(tiny_task, runs_root):
    """The plain docker image has no claude binary in it, so say so rather than failing
    inside a container forty seconds later."""
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "claude-code",
                                 "--sandbox", "docker", "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "needs the agent image" in result.output


def test_cli_stops_without_an_api_key(tiny_task, runs_root, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "claude-code",
                                 "--sandbox", "docker-agent", "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "no ANTHROPIC_API_KEY" in result.output


def test_cli_turns_the_network_on_for_a_real_agent_and_says_so(tiny_task, runs_root, tmp_path, monkeypatch):
    """Turning the network on is a real weakening, so it is announced, never silent."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "claude-code",
                                 "--sandbox", "docker-agent", "--runs-root", str(runs_root)])

    assert "needs network access to reach the API, turning it on" in result.output


def test_dummy_agents_do_not_get_the_network_by_accident(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "dummy",
                                 "--sandbox", "local", "--runs-root", str(runs_root)])

    assert "network" not in result.stdout.lower()
