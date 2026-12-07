"""Runner v0: run one attempt on this machine, with no container yet.

The order of operations here *is* the integrity of the benchmark:

    1. stage    copy repo/ and visible_tests/ into a throwaway working directory
    2. verify   assert the hidden tests are not in there, and that the staged repo does
                not already match the reference fix
    3. agent    let the agent edit whatever it likes, for as long as it is allowed
    4. grade    only now copy hidden_tests/ in, and run pytest
    5. record   write runs/<run_id>/result.json, then delete the working directory

Step 2 is the one that looks redundant and is not. It is an assertion about the thing the
whole score depends on, it costs microseconds, and it is covered by a test -- so a future
refactor that accidentally copies the task folder wholesale fails loudly instead of
quietly handing every agent the answer key.

There is no isolation in this phase. The agent runs as me, on my laptop, with my files.
That is fine for DummyAgent, which is code I wrote, and it is exactly why the real agent
does not arrive until after Docker in Phase 3.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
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

DEFAULT_RUNS_ROOT = Path("runs")

# Grading is our code on code the agent wrote, so it needs its own ceiling: an infinite
# loop in the agent's fix must not wedge a worker forever.
GRADE_TIMEOUT_SECONDS = 120

VISIBLE_TESTS_DIRNAME = "visible_tests"
HIDDEN_TESTS_DIRNAME = "hidden_tests"


class StagingError(Exception):
    """Raised when we cannot set up a working directory. Our fault, never the agent's."""


def _utc_now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def stage_workdir(task, workdir) -> Path:
    """Build the directory the agent will work in.

    Layout, flat on purpose:

        <workdir>/window.py            the repo's files, at the top level
        <workdir>/visible_tests/...    tests the agent may read and run

    Flat because the repo's modules have to be importable by the tests without any
    packaging ceremony. We put the workdir on PYTHONPATH rather than dropping a
    conftest.py at the root, because a conftest.py would be a file the agent could edit
    to change how its own grading runs. An environment variable we set from outside is
    not reachable from inside.
    """
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if not any(task.repo_dir.iterdir()):
        raise StagingError("task {} has an empty repo/".format(task.id))

    for source in sorted(task.repo_dir.rglob("*")):
        target = workdir / source.relative_to(task.repo_dir)
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    shutil.copytree(task.visible_tests_dir, workdir / VISIBLE_TESTS_DIRNAME)
    return workdir


def assert_hidden_tests_absent(task, workdir) -> None:
    """Fail loudly if any hidden test file reached the agent's workdir.

    Checked by filename anywhere in the tree, not by one expected path, because the
    danger is a copy that lands the file somewhere unexpected -- the agent only has to be
    able to *read* it for the score to stop meaning anything.

    Hidden test filenames are distinctive (`test_window_hidden.py`), so matching on the
    name is safe here. Solution files are the opposite case: `solution/window.py` is
    *supposed* to share its name with `repo/window.py`, so names tell us nothing and we
    compare content instead -- see assert_repo_is_not_already_solved.
    """
    workdir = Path(workdir)
    forbidden = set(p.name for p in task.hidden_tests_dir.rglob("*") if p.is_file())

    leaked = sorted(
        str(p.relative_to(workdir))
        for p in workdir.rglob("*")
        if p.is_file() and p.name in forbidden
    )
    if leaked:
        raise StagingError(
            "hidden tests leaked into the agent's workdir: {}".format(", ".join(leaked))
        )


def assert_repo_is_not_already_solved(task, workdir) -> None:
    """Fail if a staged file is byte-identical to its reference fix.

    Run before the agent starts, so "already fixed" can only mean one of two things, both
    of which invalidate the run: the solution leaked into the workdir, or the task's
    repo/ and solution/ are the same file and the task has no bug in it. Either way every
    agent would score a free pass, which is the exact failure this project exists to
    avoid.

    Compared by content, not by name, because the names are identical on purpose.
    """
    workdir = Path(workdir)
    already_fixed = []
    for solution_file in sorted(task.solution_dir.rglob("*")):
        if not solution_file.is_file():
            continue
        staged = workdir / solution_file.relative_to(task.solution_dir)
        if staged.is_file() and staged.read_bytes() == solution_file.read_bytes():
            already_fixed.append(str(staged.relative_to(workdir)))
    if already_fixed:
        raise StagingError(
            "staged repo already matches the reference fix: {}".format(", ".join(already_fixed))
        )


def grade(task, workdir, timeout_seconds=GRADE_TIMEOUT_SECONDS):
    """Copy the hidden tests in and run pytest. Returns (status, exit_code, output).

    Called only after the agent has stopped. The pass/fail decision comes from pytest's
    exit code, which is a documented contract, never from parsing its text output.
    """
    workdir = Path(workdir)
    hidden_target = workdir / HIDDEN_TESTS_DIRNAME
    if hidden_target.exists():
        shutil.rmtree(hidden_target)
    shutil.copytree(task.hidden_tests_dir, hidden_target)

    command = [
        sys.executable, "-m", "pytest", HIDDEN_TESTS_DIRNAME,
        "-q",
        "-p", "no:cacheprovider",   # do not litter the workdir with .pytest_cache
        "--no-header",
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(workdir),
            env=_grading_env(workdir),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as expired:
        output = (expired.stdout or "") + (expired.stderr or "")
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        # The agent's code hangs. That is wrong code, not broken infrastructure, so it is
        # a FAILED run and must not be retried.
        return FAILED, None, output + "\n[harness] grading timed out after {}s\n".format(timeout_seconds)

    output = completed.stdout + completed.stderr
    return status_for_exit_code(completed.returncode), completed.returncode, output


def _grading_env(workdir) -> dict:
    import os

    env = dict(os.environ)
    env["PYTHONPATH"] = str(workdir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_attempt(task, agent: Agent, runs_root=DEFAULT_RUNS_ROOT, attempt=1,
                run_id=None, keep_workdir=False) -> RunResult:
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
        started_at=_utc_now(),
    )

    workdir = Path(tempfile.mkdtemp(prefix="harness-{}-".format(task.id)))
    try:
        try:
            stage_workdir(task, workdir)
            assert_hidden_tests_absent(task, workdir)
            assert_repo_is_not_already_solved(task, workdir)
        except (StagingError, OSError) as exc:
            result.error = "staging failed: {}".format(exc)
            return _finish(result, started, runs_root)

        agent_started = time.monotonic()
        try:
            agent_result = agent.run(workdir, task.prompt, task.timeout_seconds)
        except Exception as exc:  # an agent must not be able to kill the worker
            result.agent_seconds = round(time.monotonic() - agent_started, 3)
            result.status = AGENT_ERROR
            result.error = "{}: {}".format(type(exc).__name__, exc)
            return _finish(result, started, runs_root)

        result.agent_seconds = round(time.monotonic() - agent_started, 3)
        result.agent_log = agent_result.log
        result.cost_usd = agent_result.cost_usd

        if not agent_result.ok:
            result.status = AGENT_ERROR
            result.error = agent_result.error or "agent reported failure"
            return _finish(result, started, runs_root)

        grade_started = time.monotonic()
        status, exit_code, output = grade(task, workdir)
        result.grade_seconds = round(time.monotonic() - grade_started, 3)
        result.status = status
        result.pytest_exit_code = exit_code
        result.test_output = output
        result.test_counts = parse_test_counts(output)
        if status == HARNESS_ERROR:
            result.error = "pytest exited {} -- check the task, not the agent".format(exit_code)
        return _finish(result, started, runs_root)
    finally:
        if keep_workdir:
            print("[harness] kept workdir {}".format(workdir), file=sys.stderr)
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def _finish(result: RunResult, started: float, runs_root) -> RunResult:
    result.duration_seconds = round(time.monotonic() - started, 3)
    result.finished_at = _utc_now()
    if runs_root is not None:
        result.write(runs_root)
    return result
