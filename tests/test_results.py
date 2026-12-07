"""Tests for RunResult and the pytest exit-code mapping."""

import json

import pytest

from harness.results import (
    AGENT_ERROR,
    FAILED,
    HARNESS_ERROR,
    PASSED,
    RunResult,
    parse_test_counts,
    status_for_exit_code,
)


def make_result(**overrides):
    base = dict(run_id="abc123", task_id="tiny", agent_name="dummy-noop", status=PASSED)
    base.update(overrides)
    return RunResult(**base)


# --- exit codes -----------------------------------------------------------------------

@pytest.mark.parametrize("code,expected", [
    (0, PASSED),
    (1, FAILED),
    (2, FAILED),          # collection error: the agent's code will not import
    (3, HARNESS_ERROR),   # pytest internal error
    (4, HARNESS_ERROR),   # we invoked pytest wrongly
    (5, HARNESS_ERROR),   # no tests collected: the task is broken
    (99, HARNESS_ERROR),  # anything unexpected is our problem until proven otherwise
])
def test_exit_code_mapping(code, expected):
    assert status_for_exit_code(code) == expected


def test_only_harness_errors_are_retryable():
    assert make_result(status=HARNESS_ERROR).retryable is True
    assert make_result(status=FAILED).retryable is False
    assert make_result(status=AGENT_ERROR).retryable is False
    assert make_result(status=PASSED).retryable is False


# --- passed ---------------------------------------------------------------------------

def test_passed_requires_clean_status():
    assert make_result(status=PASSED).passed is True
    assert make_result(status=FAILED).passed is False


def test_a_pass_with_a_reward_hacking_flag_is_not_a_pass():
    assert make_result(status=PASSED, flags=["visible_tests_modified"]).passed is False


# --- count parsing --------------------------------------------------------------------

@pytest.mark.parametrize("output,expected", [
    ("11 passed in 0.03s", {"passed": 11}),
    ("1 failed, 10 passed in 0.05s", {"failed": 1, "passed": 10}),
    ("2 errors in 0.01s", {"error": 2}),
    ("3 passed, 1 skipped in 0.02s", {"passed": 3, "skipped": 1}),
    ("", {}),
    ("no tests ran in 0.01s", {}),
])
def test_parse_test_counts(output, expected):
    assert parse_test_counts(output) == expected


def test_counts_come_from_the_last_summary_line():
    output = "5 passed in 0.1s\n\n== rerun ==\n2 failed, 1 passed in 0.1s\n"

    assert parse_test_counts(output) == {"failed": 2, "passed": 1}


# --- writing --------------------------------------------------------------------------

def test_write_creates_result_and_log_files(tmp_path):
    result = make_result(agent_log="agent said things", test_output="3 passed in 0.01s")

    path = result.write(tmp_path)

    run_dir = tmp_path / "abc123"
    assert path == run_dir / "result.json"
    assert (run_dir / "agent.log").read_text() == "agent said things"
    assert (run_dir / "test_output.txt").read_text() == "3 passed in 0.01s"


def test_result_json_holds_paths_not_giant_blobs(tmp_path):
    make_result(agent_log="x" * 5000, test_output="y" * 5000).write(tmp_path)

    data = json.loads((tmp_path / "abc123" / "result.json").read_text())

    assert "agent_log" not in data
    assert "test_output" not in data
    assert data["agent_log_path"] == "agent.log"
    assert data["passed"] is True


def test_writing_twice_overwrites_instead_of_accumulating(tmp_path):
    """Idempotency: a retry must not leave two results behind for one run_id."""
    make_result(status=HARNESS_ERROR).write(tmp_path)
    make_result(status=PASSED).write(tmp_path)

    run_dirs = sorted(p.name for p in tmp_path.iterdir())
    data = json.loads((tmp_path / "abc123" / "result.json").read_text())

    assert run_dirs == ["abc123"]
    assert data["status"] == PASSED
