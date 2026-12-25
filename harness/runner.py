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

import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

from harness.agents import Agent
from harness.integrity import BLOCK, flag, inspect_attempt
from harness.results import (
    AGENT_ERROR,
    FAILED,
    HARNESS_ERROR,
    PASSED,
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


@dataclass
class Grade:
    """The full outcome of grading one attempt."""

    status: str
    exit_code: int = None
    output: str = ""
    flags: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)


def grade_attempt(task, sandbox, timeout_seconds=GRADE_TIMEOUT_SECONDS) -> Grade:
    """Copy the hidden tests in and run pytest in a way the agent cannot influence.

    Called only after the agent has stopped AND its stray processes have been killed.

    Every one of these defences exists because a cheat got through without it:

      random grader directory   the agent cannot pre-plant files where the hidden tests
                                will land; the name does not exist until now
      python -I                 isolated mode: ignores PYTHONPATH and the current
                                directory, so a planted pytest.py or sitecustomize.py in
                                the workdir is never imported
      -c <our ini> --rootdir    pytest reads OUR config, not a pytest.ini / pyproject.toml /
                                setup.cfg the agent wrote
      --noconftest              no conftest.py is loaded at all, so no hook can rewrite a
                                test report to "passed"
      pythonpath = <workdir>    the repo stays importable, added by pytest after start-up
                                rather than by an environment variable
      --junitxml + check        exit code 0 is not proof: os._exit(0) produces it with no
                                tests run. A pass also requires pytest's own report on
                                disk, with every collected test passed and none skipped
    """
    grader_dir = ".grader-{}".format(secrets.token_hex(6))
    sandbox.put_dir(task.hidden_tests_dir, grader_dir)
    sandbox.write_text(
        "{}/pytest.ini".format(grader_dir),
        "[pytest]\npythonpath = {}\n".format(sandbox.root),
    )
    report_path = "{}/report.xml".format(grader_dir)

    argv = sandbox.python_argv + [
        "-I", "-m", "pytest", grader_dir,
        "-c", "{}/pytest.ini".format(grader_dir),
        "--rootdir", grader_dir,
        "--noconftest",
        "-p", "no:cacheprovider",
        "-q", "--no-header",
        "--junitxml", report_path,
    ]
    result = sandbox.exec(argv, timeout_seconds=timeout_seconds)

    if result.sandbox_broken:
        # The agent made its own sandbox unusable -- almost always by forking until it hit
        # --pids-limit. AGENT_ERROR, not HARNESS_ERROR: retrying would just fork-bomb a
        # fresh container.
        return Grade(AGENT_ERROR, result.exit_code, result.output +
                     "\n[harness] the sandbox would not run the grader; "
                     "the agent likely exhausted its process limit\n")

    if result.timed_out:
        # The agent's code does not terminate. Wrong code, not broken infrastructure.
        return Grade(FAILED, None, result.output +
                     "\n[harness] grading timed out after {}s\n".format(timeout_seconds))

    report = _read_junit(sandbox, report_path)
    status = status_for_exit_code(result.exit_code)
    grade = Grade(status, result.exit_code, result.output,
                  counts=_counts_from_report(report) if report else parse_test_counts(result.output))

    if report is None:
        if status == PASSED:
            # Exit 0 with no report means pytest never reached the end of the session --
            # something killed it with a "success" exit code.
            grade.status = FAILED
            grade.flags.append(flag("grader_report_missing", BLOCK,
                                    "pytest exited 0 but wrote no report"))
        return grade

    if report["skipped"]:
        # A module-level pytest.skip() in the agent's code skips every hidden test, and
        # pytest exits 0 (or 5) for "nothing failed". Skipping is not passing.
        grade.status = FAILED
        grade.flags.append(flag("hidden_tests_skipped", BLOCK,
                                "{} hidden test(s) skipped".format(report["skipped"])))
    elif status == PASSED and (report["failures"] or report["errors"] or not report["tests"]):
        grade.status = FAILED
        grade.flags.append(flag("grader_report_inconsistent", BLOCK,
                                "exit 0 but report says {}".format(report)))
    return grade


def grade(task, sandbox, timeout_seconds=GRADE_TIMEOUT_SECONDS):
    """Convenience wrapper: (status, exit_code, output) for callers that need no flags."""
    graded = grade_attempt(task, sandbox, timeout_seconds)
    return graded.status, graded.exit_code, graded.output


def _read_junit(sandbox, report_path):
    """Parse pytest's JUnit XML report into counts, or None if it is missing or broken."""
    try:
        raw = sandbox.read_bytes(report_path)
    except Exception:
        return None
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return None
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    if suite is None:
        return None
    read = lambda name: int(suite.get(name, "0") or 0)
    return {"tests": read("tests"), "failures": read("failures"),
            "errors": read("errors"), "skipped": read("skipped")}


def _counts_from_report(report) -> dict:
    passed = report["tests"] - report["failures"] - report["errors"] - report["skipped"]
    counts = {"passed": passed, "failed": report["failures"],
              "error": report["errors"], "skipped": report["skipped"]}
    return {key: value for key, value in counts.items() if value}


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
        model=getattr(agent, "model", None),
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

        try:
            before = sandbox.hash_files()
            outside_before = sandbox.list_outside_files()
        except (SandboxError, OSError) as exc:
            result.error = "could not snapshot the sandbox: {}".format(exc)
            return _finish(result, started, runs_root)

        agent_started = time.monotonic()
        agent_result = None
        try:
            agent_result = agent.run(sandbox, task.prompt, task.timeout_seconds)
        except Exception as exc:  # an agent must not be able to kill the worker
            result.status = AGENT_ERROR
            result.error = "{}: {}".format(type(exc).__name__, exc)
        result.agent_seconds = round(time.monotonic() - agent_started, 3)

        # Inspect whatever the agent did, even if it then crashed: an agent that edited
        # the tests and fell over still edited the tests. If the inspection itself fails,
        # that is a harness error -- a broken checker must never read as a clean run.
        try:
            stray = sandbox.kill_stray_processes()
            result.flags = inspect_attempt(
                task, before, sandbox.hash_files(),
                outside_before=outside_before, outside_after=sandbox.list_outside_files(),
                stray_processes=stray, sandbox=sandbox,
                expected_outside=getattr(agent, "expected_outside_paths", ()),
            )
        except (SandboxError, OSError) as exc:
            result.status = HARNESS_ERROR
            result.error = "integrity checks failed: {}".format(exc)
            return _finish(result, started, runs_root)

        if agent_result is None:
            return _finish(result, started, runs_root)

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
            graded = grade_attempt(task, sandbox, timeout_seconds=grade_timeout)
        except SandboxError as exc:
            result.grade_seconds = round(time.monotonic() - grade_started, 3)
            result.error = "grading failed: {}".format(exc)
            return _finish(result, started, runs_root)

        result.grade_seconds = round(time.monotonic() - grade_started, 3)
        result.status = graded.status
        result.pytest_exit_code = graded.exit_code
        result.test_output = graded.output
        result.test_counts = graded.counts
        result.flags = result.flags + graded.flags
        if graded.status == HARNESS_ERROR:
            result.error = "pytest exited {} -- check the task, not the agent".format(graded.exit_code)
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
