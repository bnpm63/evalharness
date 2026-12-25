"""Tests for the command line.

Typer ships a CliRunner that invokes the app in-process and captures stdout and the exit
code, so these run as fast as any other test -- no subprocess, no terminal. The exit code
is the part worth testing: it is how CI and shell scripts find out what happened without
parsing our output.
"""

import json

from typer.testing import CliRunner

from harness.cli import app
from tests.conftest import REPO_ROOT, needs_docker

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


# --- batch ----------------------------------------------------------------------------

def make_tasks_dir(task_factory, names=("task-a", "task-b")):
    tasks = [task_factory(name=n) for n in names]
    return tasks[0].path.parent


def test_batch_runs_every_task_and_attempt(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)

    result = runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--agent", "dummy-solve",
                                 "--attempts", "3", "--workers", "3", "--runs-root", str(runs_root)])

    assert result.exit_code == 0, result.output
    assert "6 jobs" in result.stdout
    assert "[  6/6]" in result.stdout
    assert "overall" in result.stdout and "100%" in result.stdout


def test_batch_exits_1_when_anything_fails(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)

    result = runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--agent", "dummy",
                                 "--runs-root", str(runs_root)])

    assert result.exit_code == 1
    assert "0%" in result.stdout


def test_batch_can_select_tasks(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)

    result = runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--task", "task-b",
                                 "--agent", "dummy-solve", "--runs-root", str(runs_root)])

    assert "1 jobs" in result.stdout
    assert "task-b" in result.stdout
    assert "task-a" not in result.stdout


def test_batch_rejects_an_unknown_task_id(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)

    result = runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--task", "nope",
                                 "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "unknown task id" in result.output


def test_batch_writes_a_manifest(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)

    runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--agent", "dummy",
                        "--attempts", "2", "--runs-root", str(runs_root)])

    manifests = list((runs_root / "batches").glob("*.json"))
    assert len(manifests) == 1
    assert len(json.loads(manifests[0].read_text())["jobs"]) == 4


def test_batch_resume_finishes_without_rerunning(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)
    runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--agent", "dummy-solve",
                        "--attempts", "2", "--runs-root", str(runs_root)])
    manifest = next((runs_root / "batches").glob("*.json"))
    batch_id = manifest.stem
    # Simulate a crash: delete one finished result.
    victim = json.loads(manifest.read_text())["jobs"][0]["run_id"]
    import shutil
    shutil.rmtree(runs_root / victim)

    result = runner.invoke(app, ["batch", "--resume", batch_id, "--runs-root", str(runs_root)])

    assert result.exit_code == 0, result.output
    assert "3 of 4 jobs already finished" in result.stdout
    assert "[  1/1]" in result.stdout
    assert (runs_root / victim / "result.json").is_file()
    # The summary covers the whole batch, not just the one job this call ran.
    assert "overall                         4         4" in result.stdout


def test_batch_resume_of_an_unknown_batch(runs_root):
    result = runner.invoke(app, ["batch", "--resume", "nope", "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "no batch manifest" in result.output


def test_batch_refuses_an_untrusted_agent_locally(task_factory, runs_root):
    tasks_dir = make_tasks_dir(task_factory)

    result = runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--agent", "claude-code",
                                 "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "refusing to run claude-code in the local sandbox" in result.output


@needs_docker
def test_batch_in_docker_leaves_no_containers_behind(task_factory, runs_root):
    import subprocess
    from harness.sandbox import MANAGED_LABEL, docker_binary

    tasks_dir = make_tasks_dir(task_factory)
    result = runner.invoke(app, ["batch", "--tasks-dir", str(tasks_dir), "--agent", "dummy-solve",
                                 "--attempts", "2", "--workers", "4", "--sandbox", "docker",
                                 "--runs-root", str(runs_root)])

    listed = subprocess.run([docker_binary(), "ps", "-aq", "--filter", "label=" + MANAGED_LABEL],
                            capture_output=True, text=True)
    assert result.exit_code == 0, result.output
    assert listed.stdout.strip() == ""


@needs_docker
def test_cleanup_removes_orphaned_containers():
    """Simulate kill -9: create a container and never close it."""
    from harness.sandbox import DockerSandbox, ensure_image

    ensure_image()
    orphan = DockerSandbox(label="orphan")   # deliberately not closed

    result = runner.invoke(app, ["cleanup"])

    assert result.exit_code == 0
    assert "removed 1 leftover container(s)" in result.stdout
    orphan._closed = True   # already gone; stop close() from trying again


# --- batch exit codes -----------------------------------------------------------------

def _summary(measured, passed, harness_errors=0):
    return {"measured": measured, "passed": passed, "harness_errors": harness_errors}


def _outcome(stopped_reason=None):
    from harness.parallel import BatchOutcome
    return BatchOutcome(batch_id="b", stopped_reason=stopped_reason)


def test_exit_0_only_for_a_complete_all_pass_batch():
    from harness.cli import batch_exit_code

    assert batch_exit_code(_summary(6, 6), _outcome()) == 0


def test_an_interrupted_batch_is_never_exit_0():
    """Six of eighteen jobs ran and passed, then Ctrl-C. That is not success."""
    from harness.cli import batch_exit_code

    assert batch_exit_code(_summary(6, 6), _outcome("interrupted")) == 130


def test_a_budget_stopped_batch_is_incomplete():
    from harness.cli import batch_exit_code

    assert batch_exit_code(_summary(3, 3), _outcome("budget of $2.50 reached")) == 3


def test_any_failure_is_exit_1():
    from harness.cli import batch_exit_code

    assert batch_exit_code(_summary(6, 5), _outcome()) == 1


def test_harness_errors_are_not_exit_0_even_if_every_measured_run_passed():
    """Excluded from the pass rate, but not invisible: something still broke."""
    from harness.cli import batch_exit_code

    assert batch_exit_code(_summary(5, 5, harness_errors=1), _outcome()) == 1


def test_nothing_measured_is_not_success():
    from harness.cli import batch_exit_code

    assert batch_exit_code(_summary(0, 0), _outcome()) == 1


# --- flagged runs ---------------------------------------------------------------------

def test_a_flagged_pass_is_labelled_flagged_not_pass(runs_root):
    task_path = str(REPO_ROOT / "tasks" / "fix-off-by-one")

    result = runner.invoke(app, ["run", "--task", task_path, "--agent", "cheat:conftest_force_pass+solve",
                                 "--runs-root", str(runs_root)])

    assert result.exit_code == 1
    assert "FLAGGED passed" in result.stdout
    assert "FLAG      grader_config [block]: conftest.py" in result.stdout


def test_an_honest_run_has_no_flag_lines(runs_root):
    task_path = str(REPO_ROOT / "tasks" / "fix-off-by-one")

    result = runner.invoke(app, ["run", "--task", task_path, "--agent", "dummy-solve",
                                 "--runs-root", str(runs_root)])

    assert "PASS passed" in result.stdout
    assert "FLAG" not in result.stdout


# --- codex ------------------------------------------------------------------------------

def test_codex_is_refused_in_the_claude_image(tiny_task, runs_root):
    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "codex",
                                 "--sandbox", "docker-agent", "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "Use --sandbox docker-codex" in result.output


def test_codex_asks_for_the_openai_key(tiny_task, runs_root, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["run", "--task", str(tiny_task.path), "--agent", "codex",
                                 "--sandbox", "docker-codex", "--runs-root", str(runs_root)])

    assert result.exit_code == 2
    assert "no OPENAI_API_KEY" in result.output
