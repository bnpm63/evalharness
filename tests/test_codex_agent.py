"""Tests for CodexAgent, without spending a cent.

Same trick as the Claude tests: `codex_bin` points at a stub script that prints whatever
JSONL the test wants, so argv, env, event parsing, cost estimation, redaction and error
handling are all exercised for free. One docker test runs the REAL binary offline with a
fake key, which proves the CLI accepts every flag we pass -- a typo there would otherwise
only show up in a paid run.
"""

import json
import textwrap

import pytest

from harness.agents import (
    CodexAgent, _is_codex_infrastructure_error, build_agent, parse_codex_events, total_usage,
)
from harness.sandbox import CODEX_IMAGE, DockerSandbox, LocalSandbox, ensure_image
from tests.conftest import needs_docker

FAKE_KEY = "sk-proj-test-0123456789abcdef"

SUCCESS = [
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i0", "type": "command_execution", "command": "pytest"}},
    {"type": "item.completed", "item": {"id": "i1", "type": "file_change"}},
    {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "Fixed the off-by-one."}},
    {"type": "turn.completed", "usage": {"input_tokens": 100_000, "cached_input_tokens": 80_000,
                                         "output_tokens": 2_000, "reasoning_output_tokens": 500}},
]


def jsonl(events):
    return "\n".join(json.dumps(e) for e in events)


@pytest.fixture
def stub(tmp_path):
    def install(body):
        source = tmp_path / "bin"
        source.mkdir(exist_ok=True)
        script = source / "codex"
        script.write_text("#!/bin/sh\n" + textwrap.dedent(body), encoding="utf-8")
        script.chmod(0o755)
        box = LocalSandbox(label="codex-test")
        box.put_dir(source)
        return box
    return install


def agent(**kwargs):
    kwargs.setdefault("codex_bin", "./codex")
    kwargs.setdefault("api_key", FAKE_KEY)
    return CodexAgent(**kwargs)


def printing(events, exit_code=0):
    return "cat <<'JSONL'\n{}\nJSONL\nexit {}\n".format(jsonl(events), exit_code)


# --- the command we build -------------------------------------------------------------

def test_argv_is_headless_and_pins_the_model():
    argv = CodexAgent().argv("fix the bug")

    assert argv[:2] == ["codex", "exec"]
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"       # pinned even by default
    assert "--json" in argv
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert "--skip-git-repo-check" in argv
    assert "--ephemeral" in argv
    assert argv[argv.index("--web-search") + 1] == "disabled"


def test_prompt_is_after_a_double_dash_so_it_cannot_be_a_flag():
    argv = CodexAgent().argv("--dangerously-do-something")

    assert argv[-2:] == ["--", "--dangerously-do-something"]


def test_model_from_the_cli_spec():
    assert build_agent("codex").model == "gpt-6.2-sol"
    assert build_agent("codex:gpt-6.3-astra").model == "gpt-6.3-astra"


def test_codex_declares_its_key_and_image():
    built = build_agent("codex")

    assert built.trusted is False
    assert built.api_key_env == "OPENAI_API_KEY"
    assert built.required_sandbox == "docker-codex"


# --- a successful run -----------------------------------------------------------------

def test_success_is_ok_with_an_estimated_cost(stub):
    box = stub(printing(SUCCESS))

    result = agent().run(box, "fix it", 30)

    assert result.ok is True
    # 100k input at $2/M + 2k output at $10/M = 0.20 + 0.02
    assert result.cost_usd == pytest.approx(0.22)
    assert "turns:      1" in result.log
    assert "last message: Fixed the off-by-one." in result.log
    assert "1 command_execution" in result.log


def test_the_key_reaches_the_cli_as_codex_api_key_and_never_the_log(stub):
    box = stub('echo "got key: $CODEX_API_KEY"\n' + printing(SUCCESS))

    result = agent().run(box, "fix it", 30)

    assert result.ok is True
    assert FAKE_KEY not in result.log
    assert "got key: ***REDACTED***" in result.log


def test_usage_is_summed_over_turns():
    events = parse_codex_events(jsonl(SUCCESS + [{"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 1}}]))

    assert total_usage(events) == {"input_tokens": 100_005, "cached_input_tokens": 80_000,
                                   "output_tokens": 2_001, "reasoning_output_tokens": 500}


def test_non_json_lines_are_skipped():
    assert parse_codex_events('warning: something\n{"type": "turn.started"}\n{broken\n') == [{"type": "turn.started"}]


def test_an_unknown_model_gets_no_cost_rather_than_a_guess(stub):
    box = stub(printing(SUCCESS))

    result = agent(model="some-future-model").run(box, "fix it", 30)

    assert result.ok is True
    assert result.cost_usd is None
    assert "unknown (no price for this model)" in result.log


def test_over_the_cost_cap_is_not_ok(stub):
    box = stub(printing(SUCCESS))

    result = agent(max_cost_usd=0.10).run(box, "fix it", 30)

    assert result.ok is False
    assert "exceeded cap" in result.error


# --- failures: every way the CLI can say "that did not work" ---------------------------

def test_a_bad_key_is_infrastructure_not_a_wrong_answer(stub):
    """The real event stream from a run with an invalid key, trimmed."""
    events = [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "turn.started"},
        {"type": "error", "message": "Reconnecting... 2/5 (unexpected status 401 Unauthorized: Incorrect API key provided)"},
        {"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized: Incorrect API key provided: sk-proj-***"}},
    ]
    box = stub(printing(events, exit_code=1))

    result = agent().run(box, "fix it", 30)

    assert result.ok is False
    assert result.infrastructure is True     # -> harness_error, kept out of the pass rate
    assert "401" in result.error


def test_not_logged_in_is_infrastructure(stub):
    box = stub('echo "Error: Not logged in. Run \\`codex login\\` or set CODEX_API_KEY." >&2\nexit 1\n')

    result = agent().run(box, "fix it", 30)

    assert result.ok is False
    assert result.infrastructure is True


def test_exit_zero_without_a_completed_turn_is_still_a_failure(stub):
    """Same lesson as the Claude agent: one signal is not enough."""
    box = stub(printing([{"type": "thread.started"}, {"type": "turn.started"}], exit_code=0))

    result = agent().run(box, "fix it", 30)

    assert result.ok is False
    assert result.infrastructure is False


def test_a_failed_turn_with_exit_zero_is_a_failure(stub):
    box = stub(printing([{"type": "turn.started"}, {"type": "turn.failed", "error": {"message": "context window exceeded"}}]))

    result = agent().run(box, "fix it", 30)

    assert result.ok is False
    assert result.infrastructure is False    # the agent's own failure: it counts
    assert "context window exceeded" in result.error


@pytest.mark.parametrize("message,expected", [
    ("unexpected status 429 Too Many Requests", True),
    ("unexpected status 503 Service Unavailable", True),
    ("insufficient_quota: You exceeded your current quota", True),
    ("context window exceeded", False),
    ("the agent gave up", False),
])
def test_infrastructure_classification(message, expected):
    assert _is_codex_infrastructure_error(message) is expected


def test_timeout_is_the_agents_failure(stub):
    box = stub("sleep 5\n")

    result = agent().run(box, "fix it", 1)

    assert result.ok is False
    assert result.infrastructure is False
    assert "timed out" in result.error


def test_no_network_fails_fast():
    class NoNetwork(LocalSandbox):
        has_network = False

    result = agent().run(NoNetwork(label="codex-nonet"), "fix it", 30)

    assert result.ok is False
    assert "network" in result.error


def test_no_key_fails_fast(stub, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)          # so no real .env is picked up
    box = stub(printing(SUCCESS))

    result = CodexAgent(codex_bin="./codex").run(box, "fix it", 30)

    assert result.ok is False
    assert "OPENAI_API_KEY" in result.error


# --- the real binary, offline, for $0 ---------------------------------------------------

@needs_docker
def test_the_real_cli_accepts_every_flag_we_pass():
    """No network and a fake key: the CLI cannot reach OpenAI, but it does parse its
    arguments and start a thread first. An unknown flag would exit 2 before that."""
    ensure_image(CODEX_IMAGE)
    with DockerSandbox(image=CODEX_IMAGE, label="codex-flags") as box:
        result = box.exec(CodexAgent().argv("say hi", box.root), timeout_seconds=15,
                          env={"CODEX_API_KEY": "sk-proj-fake-offline-0000000000"})

    assert "unexpected argument" not in result.output
    assert "thread.started" in [e.get("type") for e in parse_codex_events(result.stdout)]


@needs_docker
def test_the_codex_image_is_graded_by_the_same_pytest():
    """Comparing two agents is only fair if the thing measuring them is identical."""
    from harness.sandbox import DEFAULT_IMAGE

    versions = set()
    for image in (DEFAULT_IMAGE, CODEX_IMAGE):
        ensure_image(image)
        with DockerSandbox(image=image, label="pytest-version") as box:
            versions.add(box.exec(box.python_argv + ["-I", "-m", "pytest", "--version"], timeout_seconds=30).output.strip())

    assert len(versions) == 1, versions
