"""Tests for ClaudeCodeAgent, without spending a cent.

The trick is the same one DummyAgent uses: make the expensive thing swappable. The agent
takes a `claude_bin`, so these tests point it at a stub script that prints whatever JSON
the test wants. Everything around the model -- the argv we build, the environment we pass,
the JSON parsing, the cost accounting, the redaction, the timeout and error handling -- is
exercised for free and deterministically.

What is NOT covered here: whether Claude Code can actually fix the bug. That costs money
and needs a key, and it is one run on one task, by design.
"""

import json
import textwrap

import pytest

from harness.agents import ClaudeCodeAgent, build_agent
from harness.sandbox import LocalSandbox

FAKE_KEY = "sk-ant-test-0123456789abcdef"

SUCCESS_JSON = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "I fixed the off-by-one in window.py",
    "num_turns": 7,
    "duration_ms": 12345,
    "total_cost_usd": 0.0423,
}


@pytest.fixture
def stub(tmp_path):
    """Return install(script_body) -> a sandbox with ./claude in it."""
    def install(body, sandbox=None):
        source = tmp_path / "bin"
        source.mkdir(exist_ok=True)
        script = source / "claude"
        script.write_text("#!/bin/sh\n" + textwrap.dedent(body), encoding="utf-8")
        script.chmod(0o755)
        box = sandbox or LocalSandbox(label="claude-test")
        box.put_dir(source)
        return box
    return install


def agent(**kwargs):
    kwargs.setdefault("claude_bin", "./claude")
    kwargs.setdefault("api_key", FAKE_KEY)
    return ClaudeCodeAgent(**kwargs)


def echo_json(payload):
    return "cat <<'JSON'\n{}\nJSON\n".format(json.dumps(payload))


# --- the command we build -------------------------------------------------------------

def test_argv_is_headless_and_non_interactive():
    argv = ClaudeCodeAgent().argv("fix the bug")

    assert argv[0] == "claude"
    assert "--print" in argv                      # headless: no terminal UI
    assert "fix the bug" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert "--dangerously-skip-permissions" in argv


def test_model_is_pinned_when_given():
    argv = ClaudeCodeAgent(model="claude-opus-5").argv("fix it")

    assert argv[argv.index("--model") + 1] == "claude-opus-5"


def test_model_can_be_chosen_from_the_cli_spec():
    assert build_agent("claude-code:claude-sonnet-5-5").model == "claude-sonnet-5-5"


def test_the_prompt_is_passed_as_one_argument():
    """A prompt with spaces and quotes must not be split or re-parsed by a shell."""
    prompt = 'fix "add()" so that add(1, 2) == 3; do not change its name'

    argv = ClaudeCodeAgent().argv(prompt)

    assert prompt in argv


# --- refusing to start ------------------------------------------------------------------

def test_refuses_a_sandbox_with_no_network():
    class NoNetwork(LocalSandbox):
        has_network = False

    with NoNetwork() as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is False
    assert "needs network access" in result.error


def test_refuses_when_there_is_no_api_key(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)   # so no real .env is found

    with LocalSandbox() as box:
        result = ClaudeCodeAgent(claude_bin="./claude").run(box, "fix it", 60)

    assert result.ok is False
    assert "ANTHROPIC_API_KEY" in result.error


# --- the happy path ---------------------------------------------------------------------

def test_a_successful_run_reports_cost_and_succeeds(stub):
    with stub(echo_json(SUCCESS_JSON)) as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is True
    assert result.cost_usd == pytest.approx(0.0423)
    assert "num_turns: 7" in result.log


def test_the_api_key_reaches_the_agent(stub):
    """It has to actually arrive, or every real run fails with an auth error."""
    with stub('test -n "$ANTHROPIC_API_KEY" && echo KEY_PRESENT\n' + echo_json(SUCCESS_JSON)) as box:
        result = agent().run(box, "fix it", 60)

    assert "KEY_PRESENT" in result.log


def test_the_api_key_is_never_written_to_the_log(stub):
    """The one test I would not ship without.

    A leaked key in a committed log cannot be fixed by editing the file -- only by
    rotating the key. The stub prints it deliberately to prove redaction runs.
    """
    with stub('echo "my key is $ANTHROPIC_API_KEY"\n' + echo_json(SUCCESS_JSON)) as box:
        result = agent().run(box, "fix it", 60)

    assert FAKE_KEY not in result.log
    assert "***REDACTED***" in result.log


def test_the_agent_can_actually_edit_files(stub, tiny_task):
    """End to end through the interface: a 'model' that fixes the bug scores a pass."""
    from harness.runner import grade, stage_sandbox

    box = LocalSandbox(label="edit")
    try:
        stage_sandbox(tiny_task, box)
        stub("cat > calc.py <<'PY'\ndef add(a, b):\n    return a + b\nPY\n" + echo_json(SUCCESS_JSON),
             sandbox=box)

        agent_result = agent().run(box, tiny_task.prompt, 60)
        status, exit_code, _ = grade(tiny_task, box)
    finally:
        box.close()

    assert agent_result.ok is True
    assert status == "passed"
    assert exit_code == 0


# --- things going wrong ------------------------------------------------------------------

def test_a_failing_cli_is_an_agent_error(stub):
    """Bad key, no credit, network refused: the CLI exits non-zero with no JSON."""
    with stub('echo "Invalid API key" >&2\nexit 1\n') as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is False
    assert "claude exited 1" in result.error
    assert "Invalid API key" in result.log


def test_a_timeout_is_not_retryable(stub):
    with stub("sleep 30\n") as box:
        result = agent().run(box, "fix it", 1)

    assert result.ok is False
    assert "timed out" in result.error


def test_cost_over_the_cap_fails_the_run(stub):
    with stub(echo_json(dict(SUCCESS_JSON, total_cost_usd=2.50))) as box:
        result = agent(max_cost_usd=1.00).run(box, "fix it", 60)

    assert result.ok is False
    assert "exceeded cap" in result.error
    assert result.cost_usd == pytest.approx(2.50)   # still recorded, so the bill adds up


def test_cost_under_the_cap_is_fine(stub):
    with stub(echo_json(dict(SUCCESS_JSON, total_cost_usd=0.10))) as box:
        result = agent(max_cost_usd=1.00).run(box, "fix it", 60)

    assert result.ok is True


# --- JSON parsing is tolerant on purpose ---------------------------------------------------

def test_extra_output_before_the_json_is_tolerated(stub):
    with stub("echo 'warning: something'\n" + echo_json(SUCCESS_JSON)) as box:
        result = agent().run(box, "fix it", 60)

    assert result.cost_usd == pytest.approx(0.0423)


def test_unparseable_output_loses_the_cost_but_not_the_run(stub):
    """The contract is the exit code and the files on disk; the JSON is a bonus."""
    with stub("echo 'not json at all'\n") as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is True
    assert result.cost_usd is None


def test_json_that_is_not_an_object_is_ignored(stub):
    with stub("echo '[1, 2, 3]'\n") as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is True
    assert result.cost_usd is None


def test_a_run_with_no_cost_field_still_succeeds(stub):
    payload = {k: v for k, v in SUCCESS_JSON.items() if k != "total_cost_usd"}

    with stub(echo_json(payload)) as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is True
    assert result.cost_usd is None


# --- the safety property -------------------------------------------------------------------

def test_the_real_agent_is_never_trusted():
    assert ClaudeCodeAgent().trusted is False


# --- the bug a real run found ----------------------------------------------------------
# The CLI signals failure two ways: a non-zero exit code AND `is_error` inside the JSON it
# prints. My first version only treated "non-zero exit AND no parseable JSON" as a failure,
# so a 401 with a valid JSON body sailed through, got graded, and was recorded as the agent
# being wrong. These tests exist so that cannot come back.

AUTH_FAILURE_JSON = {
    "type": "result",
    "subtype": "success",          # yes, really: subtype says success while is_error is true
    "is_error": True,
    "result": "Invalid API key · Fix external API key",
    "api_error_status": 401,
    "api_error_type": "authentication_error",
    "num_turns": 1,
    "total_cost_usd": 0,
}


def test_an_auth_failure_is_not_recorded_as_the_agent_being_wrong(stub):
    with stub(echo_json(AUTH_FAILURE_JSON) + "exit 1\n") as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is False
    assert "Invalid API key" in result.error
    assert "401" in result.error


def test_an_auth_failure_is_classed_as_infrastructure(stub):
    """So it lands in harness_error and stays out of the pass rate."""
    with stub(echo_json(AUTH_FAILURE_JSON) + "exit 1\n") as box:
        result = agent().run(box, "fix it", 60)

    assert result.infrastructure is True


def test_is_error_alone_fails_the_run_even_on_a_zero_exit(stub):
    """Belt and braces: the JSON is checked whatever the exit code says."""
    with stub(echo_json(dict(SUCCESS_JSON, is_error=True, result="something went wrong"))) as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is False
    assert "something went wrong" in result.error


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503, 529])
def test_api_trouble_is_infrastructure_not_capability(stub, status):
    payload = dict(SUCCESS_JSON, is_error=True, api_error_status=status, result="api said no")

    with stub(echo_json(payload) + "exit 1\n") as box:
        result = agent().run(box, "fix it", 60)

    assert result.infrastructure is True


def test_an_ordinary_agent_failure_is_not_infrastructure(stub):
    """The agent gave up or produced nothing useful: that IS its capability."""
    payload = dict(SUCCESS_JSON, is_error=True, result="I could not complete the task")

    with stub(echo_json(payload) + "exit 1\n") as box:
        result = agent().run(box, "fix it", 60)

    assert result.ok is False
    assert result.infrastructure is False


def test_a_successful_run_is_never_infrastructure(stub):
    with stub(echo_json(SUCCESS_JSON)) as box:
        result = agent().run(box, "fix it", 60)

    assert result.infrastructure is False
