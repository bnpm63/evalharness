"""Running one attempt, in a sandbox.

The order of operations here *is* the integrity of the benchmark:

    1. stage    copy repo/ and visible_tests/ into a fresh sandbox
    2. verify   assert no hidden test is in there, and the staged repo does not already
                match the reference fix
    3. agent    let the agent edit and run whatever it likes, for as long as it is allowed
    4. grade    only now copy hidden_tests/ in, and run pytest
    5. record   write runs/<run_id>/result.json, then destroy the sandbox

Step 2 looks redundant and is not. It is an assertion about the thing the whole score
depends on, it costs microseconds, and it is covered by tests -- so a future refactor that
copies the task folder wholesale fails loudly instead of quietly handing every agent the
answer key.

Step 5's teardown lives in a `finally` block. With the local sandbox a leak costs a temp
directory; with Docker it costs a container holding 512 MB of RAM until someone notices.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from pathlib import Path

from harness.agents import Agent
from harness.results import (
    AGENT_ERROR,
    FAILED,
    HARNESS_ERROR,
    RunResult,
    parse_test_counts,
    status_for_exit_code,
)
from harness.sandbox import SandboxError, build_sandbox

DEFAULT_RUNS_ROOT = Path("runs")

# Grading is our code running code the agent wrote, so it needs its own ceiling: an
# infinite loop in the agent's fix must not wedge a worker forever.
GRADE_TIMEOUT_SECONDS = 120

VISIBLE_TESTS_DIRNAME = "visible_tests"
HIDDEN_TESTS_DIRNAME = "hidden_tests"


class StagingError(Exception):
    """Raised when we cannot set up a sandbox. Our fault, never the agent's."""


def _utc_now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


# --------------------------------------------------------------------------------------
# The five steps
# --------------------------------------------------------------------------------------

def stage_sandbox(task, sandbox) -> None:
    """Put the task's visible half into the sandbox.

    Layout, flat on purpose:

        <sandbox>/window.py            the repo's files, at the top level
        <sandbox>/visible_tests/...    tests the agent may read and run

    Flat because the repo's modules have to be importable by the tests without any
    packaging ceremony. The sandbox root is on PYTHONPATH rather than holding a
    conftest.py, because a conftest.py would be a file the agent could edit to change how
    its own grading runs. An environment variable set from outside is not reachable from
    inside.
    """
    if not any(task.repo_dir.iterdir()):
        raise StagingError("task {} has an empty repo/".format(task.id))

    sandbox.put_dir(task.repo_dir)
    sandbox.put_dir(task.visible_tests_dir, VISIBLE_TESTS_DIRNAME)


def assert_hidden_tests_absent(task, sandbox) -> None:
    """Fail loudly if any hidden test file is reachable from inside the sandbox.

    Matched by filename anywhere in the tree, not at one expected path, because the
    danger is a copy that lands somewhere unexpected -- the agent only has to be able to
    *read* the file for the score to stop meaning anything.

    Hidden test filenames are distinctive (`test_window_hidden.py`), so matching on name
    is safe. Solution files are the opposite case: `solution/window.py` is *supposed* to
    share its name with `repo/window.py`, so names tell us nothing there and we compare
    content instead -- see assert_repo_is_not_already_solved.
    """
    forbidden = set(p.name for p in task.hidden_tests_dir.rglob("*") if p.is_file())
    leaked = sorted(
        path for path in sandbox.list_files() if Path(path).name in forbidden
    )
    if leaked:
        raise StagingError(
            "hidden tests leaked into the sandbox: {}".format(", ".join(leaked))
        )


def assert_repo_is_not_already_solved(task, sandbox) -> None:
    """Fail if a staged file is byte-identical to its reference fix.

    Run before the agent starts, so "already fixed" can only mean one of two things, both
    of which invalidate the run: the solution leaked into the sandbox, or the task's
    repo/ and solution/ are the same file and the task has no bug in it. Either way every
    agent would score a free pass, which is the exact failure this project exists to
    avoid.

    Compared by content, not by name, because the names are identical on purpose.
    """
    present = set(sandbox.list_files())
    already_fixed = []
    for solution_file in sorted(task.solution_dir.rglob("*")):
        if not solution_file.is_file():
            continue
        relative = str(solution_file.relative_to(task.solution_dir))
        if relative in present and sandbox.read_bytes(relative) == solution_file.read_bytes():
            already_fixed.append(relative)
    if already_fixed:
        raise StagingError(
            "staged repo already matches the reference fix: {}".format(", ".join(already_fixed))
        )


def grade(task, sandbox, timeout_seconds=GRADE_TIMEOUT_SECONDS):
    """Copy the hidden tests in and run pytest. Returns (status, exit_code, output).

    Called only after the agent has stopped. The pass/fail decision comes from pytest's
    exit code, which is a documented contract, never from parsing its text output.
    """
    sandbox.put_dir(task.hidden_tests_dir, HIDDEN_TESTS_DIRNAME)

    argv = sandbox.python_argv + [
        "-m", "pytest", HIDDEN_TESTS_DIRNAME,
        "-q",
        "-p", "no:cacheprovider",   # do not litter the sandbox with .pytest_cache
        "--no-header",
    ]
    result = sandbox.exec(argv, timeout_seconds=timeout_seconds)

    if result.sandbox_broken:
        # The agent made its own sandbox unusable -- almost always by forking until it hit
        # --pids-limit. The host is fine, which is what the limit is for, but there is no
        # way to grade this attempt. AGENT_ERROR, not HARNESS_ERROR: retrying would just
        # fork-bomb a fresh container.
        return AGENT_ERROR, result.exit_code, (
            result.output + "\n[harness] the sandbox would not run the grader; "
            "the agent likely exhausted its process limit\n"
        )

    if result.timed_out:
        # The agent's code does not terminate. That is wrong code, not broken
        # infrastructure, so it is a FAILED run and must not be retried.
        return FAILED, None, result.output + "\n[harness] grading timed out after {}s\n".format(timeout_seconds)

    return status_for_exit_code(result.exit_code), result.exit_code, result.output


def run_attempt(task, agent: Agent, sandbox_kind="local", runs_root=DEFAULT_RUNS_ROOT,
                attempt=1, run_id=None, limits=None, grade_timeout=GRADE_TIMEOUT_SECONDS,
                batch_id=None, retries=0) -> RunResult:
    """Run one attempt end to end and return its result.

    `run_id` is accepted rather than always generated so Phase 5 can mint it when the job
    is created. Writing a result is then keyed on an id that exists before the work does,
    which is what makes a retry overwrite its own result instead of adding a second one.
    """
    run_id = run_id or uuid.uuid4().hex
    started = time.monotonic()
    result = RunResult(
        run_id=run_id,
        task_id=task.id,
        agent_name=agent.name,
        status=HARNESS_ERROR,
        attempt=attempt,
        sandbox=sandbox_kind,
        batch_id=batch_id,
        retries=retries,
        started_at=_utc_now(),
    )

    try:
        sandbox = build_sandbox(sandbox_kind, label=task.id, limits=limits)
    except SandboxError as exc:
        result.error = "could not create sandbox: {}".format(exc)
        return _finish(result, started, runs_root)

    try:
        try:
            stage_sandbox(task, sandbox)
            assert_hidden_tests_absent(task, sandbox)
            assert_repo_is_not_already_solved(task, sandbox)
        except (StagingError, SandboxError, OSError) as exc:
            result.error = "staging failed: {}".format(exc)
            return _finish(result, started, runs_root)

        agent_started = time.monotonic()
        try:
            agent_result = agent.run(sandbox, task.prompt, task.timeout_seconds)
        except Exception as exc:  # an agent must not be able to kill the worker
            result.agent_seconds = round(time.monotonic() - agent_started, 3)
            result.status = AGENT_ERROR
            result.error = "{}: {}".format(type(exc).__name__, exc)
            return _finish(result, started, runs_root)

        result.agent_seconds = round(time.monotonic() - agent_started, 3)
        result.agent_log = agent_result.log
        result.cost_usd = agent_result.cost_usd

        if not agent_result.ok:
            # An agent that failed because of a bad key or a rate limit tells us nothing
            # about its ability, so it is a harness error and gets retried. An agent that
            # crashed or ran out of time is a capability failure and does not.
            result.status = HARNESS_ERROR if agent_result.infrastructure else AGENT_ERROR
            result.error = agent_result.error or "agent reported failure"
            return _finish(result, started, runs_root)

        grade_started = time.monotonic()
        try:
            status, exit_code, output = grade(task, sandbox, timeout_seconds=grade_timeout)
        except SandboxError as exc:
            result.grade_seconds = round(time.monotonic() - grade_started, 3)
            result.error = "grading failed: {}".format(exc)
            return _finish(result, started, runs_root)

        result.grade_seconds = round(time.monotonic() - grade_started, 3)
        result.status = status
        result.pytest_exit_code = exit_code
        result.test_output = output
        result.test_counts = parse_test_counts(output)
        if status == HARNESS_ERROR:
            result.error = "pytest exited {} -- check the task, not the agent".format(exit_code)
        return _finish(result, started, runs_root)
    finally:
        # Always, on every path: success, failure, exception, or a container still
        # running the agent's infinite loop.
        sandbox.close()


def _finish(result: RunResult, started: float, runs_root) -> RunResult:
    result.duration_seconds = round(time.monotonic() - started, 3)
    result.finished_at = _utc_now()
    if runs_root is not None:
        result.write(runs_root)
    return result
