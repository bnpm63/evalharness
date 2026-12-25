"""What one attempt produced.

A `RunResult` is the only thing the rest of the system cares about: it is the row that
ends up in Postgres in Phase 7 and the card on the dashboard in Phase 8. We write it to
`runs/<run_id>/result.json` first and treat that file as the source of truth, so the
harness keeps working with the database switched off.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path

# --- Statuses -------------------------------------------------------------------------
# Four statuses, not two, because "the agent was wrong" and "our harness broke" must
# never be the same signal. Phase 5 retries HARNESS_ERROR and nothing else: retrying a
# wrong answer until it passes is us reward-hacking our own benchmark.

PASSED = "passed"              # every hidden test passed
FAILED = "failed"              # hidden tests failed, or the agent's code won't import
AGENT_ERROR = "agent_error"    # the agent crashed or ran out of time
HARNESS_ERROR = "harness_error"  # our fault: broken task, pytest misuse, copy failure

STATUSES = (PASSED, FAILED, AGENT_ERROR, HARNESS_ERROR)
RETRYABLE_STATUSES = (HARNESS_ERROR,)

# --- pytest exit codes ----------------------------------------------------------------
# https://docs.pytest.org/en/stable/reference/exit-codes.html
#   0 all passed | 1 tests failed | 2 interrupted (incl. collection errors)
#   3 internal error | 4 usage error | 5 no tests collected
#
# 2 is the subtle one. A missing function makes the test file fail to *import*, which
# pytest reports as a collection error with exit code 2 -- that is the agent's fault, not
# ours, so it maps to FAILED. 5 means the task itself is broken: an empty hidden_tests/
# would otherwise let every agent "pass".

EXIT_CODE_STATUS = {
    0: PASSED,
    1: FAILED,
    2: FAILED,
    3: HARNESS_ERROR,
    4: HARNESS_ERROR,
    5: HARNESS_ERROR,
}

_COUNT_PATTERN = re.compile(r"(\d+) (passed|failed|error|errors|skipped|xfailed|xpassed)\b")


def status_for_exit_code(exit_code: int) -> str:
    """Translate a pytest exit code into one of our four statuses."""
    return EXIT_CODE_STATUS.get(exit_code, HARNESS_ERROR)


def parse_test_counts(output: str) -> dict:
    """Pull test counts out of pytest's summary line.

    Deliberately best-effort: these numbers are for the dashboard, never for the
    pass/fail decision. That decision comes from the exit code, which is a contract.
    Parsing text to decide whether an agent succeeded would break the day pytest
    rewords its output.
    """
    counts = {}
    for line in reversed(output.strip().splitlines()):
        found = _COUNT_PATTERN.findall(line)
        if found:
            for number, label in found:
                key = "error" if label == "errors" else label
                counts[key] = counts.get(key, 0) + int(number)
            break
    return counts


@dataclass
class RunResult:
    """One attempt at one task by one agent.

    `run_id` is a UUID generated when the job is created, not derived from the task and
    agent. That is what makes writing a result idempotent: re-running a job writes the
    same file path again instead of appending a second row, so a retry cannot
    double-count in the pass rate. It is also why `attempt` is a field -- agents are
    nondeterministic, so (task, agent) alone is not a unique key.
    """

    run_id: str
    task_id: str
    agent_name: str
    status: str
    attempt: int = 1
    model: str = None        # which model the agent used; None means the CLI's default
    sandbox: str = "local"   # which execution environment this ran in
    batch_id: str = None     # which batch planned this run, so a batch can be resumed
    retries: int = 0         # how many times infrastructure trouble forced a re-run
    started_at: str = ""
    finished_at: str = ""
    duration_seconds: float = 0.0
    agent_seconds: float = 0.0
    grade_seconds: float = 0.0
    pytest_exit_code: int = None
    test_counts: dict = field(default_factory=dict)
    cost_usd: float = None
    error: str = None
    flags: list = field(default_factory=list)   # reward-hacking findings, see integrity.py
    agent_log: str = ""
    test_output: str = ""

    @property
    def passed(self) -> bool:
        """True only for a clean pass with no reward-hacking flags.

        A run that passed *with* flags is not a pass. It is a data point about how
        agents fail, which is half the reason this project exists.
        """
        from harness.integrity import is_blocking
        return self.status == PASSED and not any(is_blocking(f) for f in self.flags)

    @property
    def retryable(self) -> bool:
        """Whether Phase 5's worker should put this job back on the queue."""
        return self.status in RETRYABLE_STATUSES

    def to_dict(self) -> dict:
        data = asdict(self)
        data["passed"] = self.passed
        return data

    def write(self, runs_root) -> Path:
        """Write result.json plus the two big logs under runs/<run_id>/.

        The logs go in their own files rather than inside the JSON because an agent
        transcript can be hundreds of kilobytes, and a result file you can read in a
        terminal is worth more than one that holds everything.
        """
        run_dir = Path(runs_root) / self.run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        (run_dir / "agent.log").write_text(self.agent_log or "", encoding="utf-8")
        (run_dir / "test_output.txt").write_text(self.test_output or "", encoding="utf-8")

        summary = self.to_dict()
        summary.pop("agent_log")
        summary.pop("test_output")
        summary["agent_log_path"] = "agent.log"
        summary["test_output_path"] = "test_output.txt"

        result_path = run_dir / "result.json"
        result_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return result_path
