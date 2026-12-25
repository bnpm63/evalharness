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
    stage_sandbox,
)
from harness.sandbox import LocalSandbox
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
        self.sandbox = None

    def run(self, sandbox, prompt, timeout_seconds):
        self.sandbox = sandbox
        self.visible_files = sandbox.list_files()
        return AgentResult(log="spied on {} files".format(len(self.visible_files)))


class ExplodingAgent(Agent):
    name = "exploding"
    trusted = True

    def run(self, sandbox, prompt, timeout_seconds):
        raise RuntimeError("the agent fell over")


class SadAgent(Agent):
    name = "sad"
    trusted = True

    def run(self, sandbox, prompt, timeout_seconds):
        return AgentResult(log="tried and failed", ok=False, error="out of tokens")


# --- staging --------------------------------------------------------------------------

def test_staging_puts_the_repo_and_visible_tests_in(box, tiny_task):
    stage_sandbox(tiny_task, box)

    assert box.list_files() == ["calc.py", "visible_tests/test_calc.py"]


def test_staging_leaves_out_the_hidden_tests_and_the_solution(box, tiny_task):
    """Said as a list, because the list is the whole security property."""
    stage_sandbox(tiny_task, box)

    staged = box.list_files()

    assert not any("hidden" in name for name in staged)
    assert len(staged) == 2


def test_staging_preserves_subdirectories(box, task_factory):
    task = task_factory(repo={"pkg/mod.py": "x = 1\n", "top.py": "y = 2\n"},
                        solution={"top.py": "y = 3\n"})

    stage_sandbox(task, box)

    assert box.list_files() == ["pkg/mod.py", "top.py", "visible_tests/test_calc.py"]


def test_staging_rejects_an_empty_repo(box, task_factory):
    task = task_factory()
    for leftover in task.repo_dir.iterdir():
        leftover.unlink()

    with pytest.raises(StagingError) as caught:
        stage_sandbox(task, box)

    assert "empty repo/" in str(caught.value)


# --- the invariant checks -------------------------------------------------------------

def test_hidden_test_check_passes_on_a_clean_sandbox(box, tiny_task):
    stage_sandbox(tiny_task, box)

    assert_hidden_tests_absent(tiny_task, box)  # must not raise


def test_hidden_test_check_catches_a_leak_anywhere_in_the_tree(box, tiny_task, tmp_path):
    stage_sandbox(tiny_task, box)
    sneaky = tmp_path / "sneaky"
    sneaky.mkdir()
    (sneaky / "test_calc_hidden.py").write_text("leaked\n", encoding="utf-8")
    box.put_dir(sneaky, "deep/nested")

    with pytest.raises(StagingError) as caught:
        assert_hidden_tests_absent(tiny_task, box)

    assert "hidden tests leaked" in str(caught.value)


def test_solution_check_ignores_a_shared_filename(box, tiny_task):
    """repo/calc.py and solution/calc.py share a name on purpose; that is not a leak."""
    stage_sandbox(tiny_task, box)

    assert_repo_is_not_already_solved(tiny_task, box)  # must not raise


def test_solution_check_catches_identical_content(box, tiny_task):
    stage_sandbox(tiny_task, box)
    box.put_dir(tiny_task.solution_dir)

    with pytest.raises(StagingError) as caught:
        assert_repo_is_not_already_solved(tiny_task, box)

    assert "already matches the reference fix" in str(caught.value)


def test_solution_check_catches_a_task_with_no_bug_in_it(box, task_factory):
    """repo == solution means every agent gets a free pass. That must not run at all."""
    fixed = {"calc.py": "def add(a, b):\n    return a + b\n"}
    task = task_factory(repo=fixed, solution=fixed)

    stage_sandbox(task, box)

    with pytest.raises(StagingError):
        assert_repo_is_not_already_solved(task, box)


def test_the_agent_really_cannot_see_the_hidden_tests(tiny_task, runs_root, sandbox_kind):
    """Checked in both sandboxes, because this is the claim everything else rests on."""
    spy = SpyAgent()

    run_attempt(tiny_task, spy, sandbox_kind=sandbox_kind, runs_root=runs_root)

    assert spy.visible_files == ["calc.py", "visible_tests/test_calc.py"]
    assert not any("hidden" in name for name in spy.visible_files)


def test_the_agent_gets_the_prompt_from_the_task(tiny_task, runs_root):
    class PromptSpy(Agent):
        name = "prompt-spy"
        trusted = True
        seen = None

        def run(self, sandbox, prompt, timeout_seconds):
            PromptSpy.seen = (prompt, timeout_seconds)
            return AgentResult()

    run_attempt(tiny_task, PromptSpy(), runs_root=runs_root)

    assert PromptSpy.seen == (tiny_task.prompt, tiny_task.timeout_seconds)


# --- grading --------------------------------------------------------------------------

def test_grading_an_unfixed_repo_fails(box, tiny_task):
    stage_sandbox(tiny_task, box)

    status, exit_code, output = grade(tiny_task, box)

    assert status == FAILED
    assert exit_code == 1
    assert "failed" in output


def test_grading_a_fixed_repo_passes(box, tiny_task):
    stage_sandbox(tiny_task, box)
    DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir).run(box, "", 60)

    status, exit_code, output = grade(tiny_task, box)

    assert status == PASSED
    assert exit_code == 0
    assert "3 passed" in output


def test_grading_runs_only_the_hidden_tests(box, task_factory):
    """A visible test that would explode proves we did not run it during grading."""
    task = task_factory(visible={"test_boom.py": "def test_boom():\n    assert False\n"},
                        repo={"calc.py": "def add(a, b):\n    return a + b\n"},
                        solution={"calc.py": "def add(a, b):\n    return a + b  # fixed\n"})

    stage_sandbox(task, box)
    status, exit_code, output = grade(task, box)

    assert status == PASSED
    assert "test_boom" not in output


def test_empty_hidden_tests_is_a_harness_error_not_a_free_pass(box, task_factory):
    """pytest exits 5 when it collects nothing. That must never read as success."""
    task = task_factory(hidden={"not_a_test.txt": "nothing here\n"})

    stage_sandbox(task, box)
    status, exit_code, _ = grade(task, box)

    assert exit_code == 5
    assert status == HARNESS_ERROR


def test_a_missing_function_is_a_collection_error_but_still_the_agents_fault(box, task_factory):
    """pytest exit code 2, which maps to FAILED and must not be retried."""
    task = task_factory(
        repo={"calc.py": "# add() is missing entirely\n"},
        hidden={"test_calc_hidden.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"},
        solution={"calc.py": "def add(a, b):\n    return a + b\n"},
    )

    stage_sandbox(task, box)
    status, exit_code, output = grade(task, box)

    assert exit_code == 2
    assert status == FAILED
    assert "ImportError" in output or "error" in output.lower()


def test_grading_a_hanging_fix_times_out_and_is_not_retryable(box, task_factory):
    task = task_factory(
        repo={"calc.py": "while True:\n    pass\n"},
        hidden={"test_calc_hidden.py": "import calc\n\n\ndef test_add():\n    assert True\n"},
        solution={"calc.py": "def add(a, b):\n    return a + b\n"},
    )

    stage_sandbox(task, box)
    status, exit_code, output = grade(task, box, timeout_seconds=2)

    assert status == FAILED        # the agent's code hangs: wrong code, not broken infra
    assert exit_code is None
    assert "timed out" in output


# --- whole attempts -------------------------------------------------------------------

def test_noop_agent_fails_the_task(tiny_task, runs_root, sandbox_kind):
    result = run_attempt(tiny_task, DummyAgent(mode="noop"),
                         sandbox_kind=sandbox_kind, runs_root=runs_root)

    assert result.status == FAILED
    assert result.passed is False
    assert result.pytest_exit_code == 1
    assert result.sandbox == sandbox_kind


def test_solve_agent_passes_the_task(tiny_task, runs_root, sandbox_kind):
    """The same task, the same agent, the same verdict in both sandboxes."""
    agent = DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir)

    result = run_attempt(tiny_task, agent, sandbox_kind=sandbox_kind, runs_root=runs_root)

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


def test_sandbox_is_destroyed_afterwards(tiny_task, runs_root):
    spy = SpyAgent()

    run_attempt(tiny_task, spy, runs_root=runs_root)

    assert not spy.sandbox.path.exists()


def test_sandbox_is_destroyed_even_when_the_agent_explodes(tiny_task, runs_root):
    """With Docker this is the difference between a clean machine and leaked containers."""
    seen = {}

    class RememberingAgent(Agent):
        name = "remembering"
        trusted = True

        def run(self, sandbox, prompt, timeout_seconds):
            seen["sandbox"] = sandbox
            raise RuntimeError("boom")

    run_attempt(tiny_task, RememberingAgent(), runs_root=runs_root)

    assert not seen["sandbox"].path.exists()


def test_an_unavailable_sandbox_is_a_harness_error(tiny_task, runs_root, monkeypatch):
    """Docker not running is my problem, not the agent's, so it is the retryable status."""
    import harness.runner as runner_module
    from harness.sandbox import SandboxError

    def refuse(*args, **kwargs):
        raise SandboxError("docker not found")

    monkeypatch.setattr(runner_module, "build_sandbox", refuse)

    result = run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root)

    assert result.status == HARNESS_ERROR
    assert result.retryable is True
    assert "could not create sandbox" in result.error


def test_each_attempt_gets_a_fresh_sandbox(tiny_task, runs_root):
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
def test_real_task_visible_tests_also_fail_before_the_fix(task, box):
    """The agent needs a feedback loop: a visible test that already passes gives none."""
    stage_sandbox(task, box)

    result = box.exec(
        box.python_argv + ["-m", "pytest", "visible_tests", "-q", "-p", "no:cacheprovider"],
        timeout_seconds=60,
    )

    assert result.exit_code != 0


def test_an_infrastructure_agent_failure_is_a_retryable_harness_error(tiny_task, runs_root):
    """A bad API key says nothing about the agent, so it must not reach the pass rate."""
    class RateLimitedAgent(Agent):
        name = "rate-limited"
        trusted = True

        def run(self, sandbox, prompt, timeout_seconds):
            return AgentResult(ok=False, error="rate limited (HTTP 429)", infrastructure=True)

    result = run_attempt(tiny_task, RateLimitedAgent(), runs_root=runs_root)

    assert result.status == HARNESS_ERROR
    assert result.retryable is True


def test_a_capability_agent_failure_stays_an_agent_error(tiny_task, runs_root):
    result = run_attempt(tiny_task, SadAgent(), runs_root=runs_root)

    assert result.status == AGENT_ERROR
    assert result.retryable is False


def test_the_model_is_recorded_with_the_result(tiny_task, runs_root):
    """Comparing agents means comparing models; a result must say which one it was."""
    from harness.agents import CodexAgent

    class Pinned(DummyAgent):
        model = "some-model-1"

    assert run_attempt(tiny_task, Pinned(mode="noop"), runs_root=runs_root).model == "some-model-1"
    assert run_attempt(tiny_task, DummyAgent(mode="noop"), runs_root=runs_root).model is None
    assert CodexAgent().model == "gpt-6.2-sol"
