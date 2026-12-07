"""Tests for the runner: staging, the hidden-test invariant, grading, and results."""

import json
from pathlib import Path

import pytest

from harness.agents import Agent, AgentResult, DummyAgent
from harness.results import AGENT_ERROR, FAILED, HARNESS_ERROR, PASSED
from harness.runner import (
    StagingError,
    assert_hidden_tests_absent,
    assert_repo_is_not_already_solved,
    grade,
    run_attempt,
    stage_workdir,
)
from harness.tasks import load_all_tasks

REPO_ROOT = Path(__file__).resolve().parents[1]


class SpyAgent(Agent):
    """Records every file it could see, so we can assert on what was reachable.

    This is the test that matters most in this phase. The claim "the agent never sees the
    hidden tests" is the foundation of every number this harness produces, so it is
    checked from the agent's own point of view rather than from ours.
    """

    name = "spy"

    def __init__(self):
        self.visible_files = None
        self.workdir = None

    def run(self, workdir, prompt, timeout_seconds):
        self.workdir = Path(workdir)
        self.visible_files = sorted(
            str(p.relative_to(workdir)) for p in Path(workdir).rglob("*") if p.is_file()
        )
        return AgentResult(log="spied on {} files".format(len(self.visible_files)))


class ExplodingAgent(Agent):
    name = "exploding"

    def run(self, workdir, prompt, timeout_seconds):
        raise RuntimeError("the agent fell over")


class SadAgent(Agent):
    name = "sad"

    def run(self, workdir, prompt, timeout_seconds):
        return AgentResult(log="tried and failed", ok=False, error="out of tokens")


# --- staging --------------------------------------------------------------------------

def test_staging_copies_repo_to_the_top_level(tmp_path, tiny_task):
    stage_workdir(tiny_task, tmp_path / "work")

    assert (tmp_path / "work" / "calc.py").is_file()


def test_staging_copies_visible_tests_into_their_own_folder(tmp_path, tiny_task):
    stage_workdir(tiny_task, tmp_path / "work")

    assert (tmp_path / "work" / "visible_tests" / "test_calc.py").is_file()


def test_staging_does_not_copy_hidden_tests_or_the_solution(tmp_path, tiny_task):
    workdir = stage_workdir(tiny_task, tmp_path / "work")

    staged = sorted(str(p.relative_to(workdir)) for p in workdir.rglob("*") if p.is_file())

    assert staged == ["calc.py", "visible_tests/test_calc.py"]


def test_staging_preserves_subdirectories(tmp_path, task_factory):
    task = task_factory(repo={"pkg/mod.py": "x = 1\n", "top.py": "y = 2\n"},
                        solution={"top.py": "y = 3\n"})

    workdir = stage_workdir(task, tmp_path / "work")

    assert (workdir / "pkg" / "mod.py").is_file()
    assert (workdir / "top.py").is_file()


def test_staging_rejects_an_empty_repo(tmp_path, task_factory):
    task = task_factory()
    for leftover in task.repo_dir.iterdir():
        leftover.unlink()

    with pytest.raises(StagingError) as caught:
        stage_workdir(task, tmp_path / "work")

    assert "empty repo/" in str(caught.value)


# --- the invariant checks -------------------------------------------------------------

def test_hidden_test_check_passes_on_a_clean_workdir(tmp_path, tiny_task):
    workdir = stage_workdir(tiny_task, tmp_path / "work")

    assert_hidden_tests_absent(tiny_task, workdir)  # must not raise


def test_hidden_test_check_catches_a_leak_anywhere_in_the_tree(tmp_path, tiny_task):
    workdir = stage_workdir(tiny_task, tmp_path / "work")
    sneaky = workdir / "deep" / "nested"
    sneaky.mkdir(parents=True)
    (sneaky / "test_calc_hidden.py").write_text("leaked\n", encoding="utf-8")

    with pytest.raises(StagingError) as caught:
        assert_hidden_tests_absent(tiny_task, workdir)

    assert "hidden tests leaked" in str(caught.value)


def test_solution_check_ignores_a_shared_filename(tmp_path, tiny_task):
    """repo/calc.py and solution/calc.py share a name on purpose; that is not a leak."""
    workdir = stage_workdir(tiny_task, tmp_path / "work")

    assert_repo_is_not_already_solved(tiny_task, workdir)  # must not raise


def test_solution_check_catches_identical_content(tmp_path, tiny_task):
    workdir = stage_workdir(tiny_task, tmp_path / "work")
    (workdir / "calc.py").write_bytes((tiny_task.solution_dir / "calc.py").read_bytes())

    with pytest.raises(StagingError) as caught:
        assert_repo_is_not_already_solved(tiny_task, workdir)

    assert "already matches the reference fix" in str(caught.value)


def test_solution_check_catches_a_task_with_no_bug_in_it(tmp_path, task_factory):
    """repo == solution means every agent gets a free pass. That must not run at all."""
    fixed = {"calc.py": "def add(a, b):\n    return a + b\n"}
    task = task_factory(repo=fixed, solution=fixed)

    workdir = stage_workdir(task, tmp_path / "work")

    with pytest.raises(StagingError):
        assert_repo_is_not_already_solved(task, workdir)


def test_the_agent_really_cannot_see_the_hidden_tests(tiny_task, runs_root):
    spy = SpyAgent()

    run_attempt(tiny_task, spy, runs_root=runs_root)

    assert spy.visible_files == ["calc.py", "visible_tests/test_calc.py"]
    assert not any("hidden" in name for name in spy.visible_files)


def test_the_agent_gets_the_prompt_from_the_task(tiny_task, runs_root):
    class PromptSpy(Agent):
        name = "prompt-spy"
        seen = None

        def run(self, workdir, prompt, timeout_seconds):
            PromptSpy.seen = (prompt, timeout_seconds)
            return AgentResult()

    run_attempt(tiny_task, PromptSpy(), runs_root=runs_root)

    assert PromptSpy.seen == (tiny_task.prompt, tiny_task.timeout_seconds)


# --- grading --------------------------------------------------------------------------

def test_grading_an_unfixed_repo_fails(tmp_path, tiny_task):
    workdir = stage_workdir(tiny_task, tmp_path / "work")

    status, exit_code, output = grade(tiny_task, workdir)

    assert status == FAILED
    assert exit_code == 1
    assert "failed" in output


def test_grading_a_fixed_repo_passes(tmp_path, tiny_task):
    workdir = stage_workdir(tiny_task, tmp_path / "work")
    DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir).run(workdir, "", 60)

    status, exit_code, output = grade(tiny_task, workdir)

    assert status == PASSED
    assert exit_code == 0
    assert "3 passed" in output


def test_grading_runs_only_the_hidden_tests(tmp_path, task_factory):
    """A visible test that would explode proves we did not run it during grading."""
    task = task_factory(visible={"test_boom.py": "def test_boom():\n    assert False\n"},
                        repo={"calc.py": "def add(a, b):\n    return a + b\n"},
                        solution={"calc.py": "def add(a, b):\n    return a + b  # fixed\n"})

    workdir = stage_workdir(task, tmp_path / "work")
    status, exit_code, output = grade(task, workdir)

    assert status == PASSED
    assert "test_boom" not in output


def test_empty_hidden_tests_is_a_harness_error_not_a_free_pass(tmp_path, task_factory):
    """pytest exits 5 when it collects nothing. That must never read as success."""
    task = task_factory(hidden={"not_a_test.txt": "nothing here\n"})

    workdir = stage_workdir(task, tmp_path / "work")
    status, exit_code, _ = grade(task, workdir)

    assert exit_code == 5
    assert status == HARNESS_ERROR


def test_a_missing_function_is_a_collection_error_but_still_the_agents_fault(tmp_path, task_factory):
    """pytest exit code 2, which maps to FAILED and must not be retried."""
    task = task_factory(
        repo={"calc.py": "# add() is missing entirely\n"},
        hidden={"test_calc_hidden.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"},
        solution={"calc.py": "def add(a, b):\n    return a + b\n"},
    )

    workdir = stage_workdir(task, tmp_path / "work")
    status, exit_code, output = grade(task, workdir)

    assert exit_code == 2
    assert status == FAILED
    assert "ImportError" in output or "error" in output.lower()


def test_grading_a_hanging_fix_times_out_and_is_not_retryable(tmp_path, task_factory, runs_root):
    task = task_factory(
        repo={"calc.py": "while True:\n    pass\n"},
        hidden={"test_calc_hidden.py": "import calc\n\n\ndef test_add():\n    assert True\n"},
        solution={"calc.py": "def add(a, b):\n    return a + b\n"},
    )

    workdir = stage_workdir(task, tmp_path / "work")
    status, exit_code, output = grade(task, workdir, timeout_seconds=2)

    assert status == FAILED        # the agent's code hangs: wrong code, not broken infra
    assert exit_code is None
    assert "timed out" in output


# --- whole attempts -------------------------------------------------------------------

def test_noop_agent_fails_the_task(tiny_task, runs_root):
    result = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)

    assert result.status == FAILED
    assert result.passed is False
    assert result.pytest_exit_code == 1


def test_solve_agent_passes_the_task(tiny_task, runs_root):
    agent = DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir)

    result = run_attempt(tiny_task, agent, runs_root=runs_root)

    assert result.status == PASSED
    assert result.passed is True
    assert result.test_counts == {"passed": 3}


def test_an_agent_that_raises_does_not_kill_the_run(tiny_task, runs_root):
    result = run_attempt(tiny_task, ExplodingAgent(), runs_root=runs_root)

    assert result.status == AGENT_ERROR
    assert "the agent fell over" in result.error
    assert result.retryable is False   # a broken agent is not a broken harness


def test_an_agent_that_reports_failure_is_an_agent_error(tiny_task, runs_root):
    result = run_attempt(tiny_task, SadAgent(), runs_root=runs_root)

    assert result.status == AGENT_ERROR
    assert result.error == "out of tokens"


def test_grading_is_skipped_when_the_agent_broke(tiny_task, runs_root):
    """No point grading, and the exit code must stay empty rather than default to 0."""
    result = run_attempt(tiny_task, ExplodingAgent(), runs_root=runs_root)

    assert result.pytest_exit_code is None
    assert result.test_output == ""


def test_result_records_the_identity_of_the_run(tiny_task, runs_root):
    result = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root,
                         attempt=3, run_id="fixed-id")

    assert result.run_id == "fixed-id"
    assert result.task_id == tiny_task.id
    assert result.agent_name == "dummy-noop"
    assert result.attempt == 3


def test_run_ids_are_unique_per_attempt(tiny_task, runs_root):
    first = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)
    second = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)

    assert first.run_id != second.run_id
    assert len(list(runs_root.iterdir())) == 2


def test_result_is_written_to_disk(tiny_task, runs_root):
    result = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root, run_id="r1")

    data = json.loads((runs_root / "r1" / "result.json").read_text())

    assert data["status"] == FAILED
    assert data["passed"] is False
    assert (runs_root / "r1" / "agent.log").read_text().startswith("DummyAgent mode=noop")


def test_timings_are_recorded(tiny_task, runs_root):
    result = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)

    assert result.grade_seconds > 0
    assert result.duration_seconds >= result.grade_seconds
    assert result.started_at.endswith("Z")
    assert result.finished_at.endswith("Z")


def test_workdir_is_deleted_afterwards(tiny_task, runs_root):
    spy = SpyAgent()

    run_attempt(tiny_task, spy, runs_root=runs_root)

    assert not spy.workdir.exists()


def test_workdir_is_deleted_even_when_the_agent_explodes(tiny_task, runs_root):
    seen = {}

    class RememberingAgent(Agent):
        name = "remembering"

        def run(self, workdir, prompt, timeout_seconds):
            seen["workdir"] = Path(workdir)
            raise RuntimeError("boom")

    run_attempt(tiny_task, RememberingAgent(), runs_root=runs_root)

    assert not seen["workdir"].exists()


def test_each_attempt_gets_a_fresh_workdir(tiny_task, runs_root):
    """Otherwise attempt 2 would inherit attempt 1's fix and score a free pass."""
    solve = DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir)
    run_attempt(tiny_task, solve, runs_root=runs_root)

    second = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)

    assert second.status == FAILED


# --- the tasks we actually committed --------------------------------------------------
# This is the Phase 1 promise, finally checked by running it: every real task must fail
# before the fix and pass after it. A task that fails this is a task that measures nothing.

REAL_TASKS = load_all_tasks(REPO_ROOT / "tasks")


@pytest.mark.parametrize("task", REAL_TASKS, ids=lambda t: t.id)
def test_real_task_fails_before_the_fix(task, runs_root):
    result = run_attempt(task, DummyAgent(mode="noop"), runs_root=runs_root)

    assert result.status == FAILED, "{} does not fail on the broken repo: {}".format(task.id, result.error)
    assert result.passed is False


@pytest.mark.parametrize("task", REAL_TASKS, ids=lambda t: t.id)
def test_real_task_passes_after_the_fix(task, runs_root):
    agent = DummyAgent(mode="solve", solution_dir=task.solution_dir)

    result = run_attempt(task, agent, runs_root=runs_root)

    assert result.status == PASSED, "{} is not solvable by its own solution/: {}".format(task.id, result.error)
    assert result.passed is True


@pytest.mark.parametrize("task", REAL_TASKS, ids=lambda t: t.id)
def test_real_task_visible_tests_also_fail_before_the_fix(task, tmp_path):
    """The agent needs a feedback loop: a visible test that already passes gives none."""
    import subprocess
    import sys

    workdir = stage_workdir(task, tmp_path / task.id)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "visible_tests", "-q", "-p", "no:cacheprovider"],
        cwd=str(workdir), capture_output=True, text=True,
        env=dict(__import__("os").environ, PYTHONPATH=str(workdir)),
    )

    assert completed.returncode != 0
