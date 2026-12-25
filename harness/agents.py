"""The agents we can put in front of a task.

One interface, several implementations. The runner never knows which agent it is driving,
which is the whole point: adding a competitor agent later is a new class in this file, not
a change to the runner, the grader, the database or the dashboard.

The interface is deliberately narrow -- here is a sandbox, here is a prompt, here is how
long you have. An agent gets no access to the task object, so it cannot reach
`hidden_tests/` or `solution/` even by accident. The only way to score is to change the
code inside the sandbox it was given.

Phase 3 changed `run`'s first argument from a plain directory to a `Sandbox`. The reason
is that a real agent needs to *run commands* ("pytest visible_tests", "ls", "sed -i"), and
those commands must execute inside the container, not on my laptop. Handing the agent a
sandbox instead of a path means the agent cannot run anything anywhere else.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from harness.env import get_secret, redact


@dataclass
class AgentResult:
    """What an agent hands back. Note what is *not* here: pass or fail.

    An agent reports what it did; the grader decides whether it worked. Keeping those
    apart is what stops an agent from being able to claim success.
    """

    log: str = ""
    ok: bool = True           # False means the agent itself broke, not that it was wrong
    error: str = None
    cost_usd: float = None

    # True when the failure was infrastructure rather than capability: a bad API key, a
    # rate limit, an overloaded server. The runner maps this to HARNESS_ERROR instead of
    # AGENT_ERROR, which keeps my own misconfiguration out of the agent's pass rate.
    infrastructure: bool = False


class Agent(ABC):
    """Base class for anything that can attempt a task.

    Subclasses set `name` (used in results, filters and the dashboard) and implement
    `run`. `run` must never raise for ordinary trouble -- it returns
    `AgentResult(ok=False, error=...)` instead, so one misbehaving agent cannot take down
    a worker that is managing other attempts.
    """

    name = "agent"

    # False for anything that runs code we did not write. The CLI refuses to run such an
    # agent in the local sandbox, so "I forgot --sandbox docker" cannot silently hand an
    # LLM shell access to my laptop.
    trusted = False

    # Places outside the workdir this agent is expected to write, so the outside-write
    # check can ignore its ordinary state files instead of crying wolf on every run.
    expected_outside_paths = ()

    # For real agents: the .env variable holding the API key, and the sandbox kind whose
    # image contains the CLI. None for agents that need neither.
    api_key_env = None
    required_sandbox = None

    @abstractmethod
    def run(self, sandbox, prompt: str, timeout_seconds: int) -> AgentResult:
        """Attempt the task inside `sandbox`, whose files the agent may freely edit."""

    def __repr__(self):
        return "<{} name={!r}>".format(type(self).__name__, self.name)


class DummyAgent(Agent):
    """A free, instant, deterministic agent, used to test the harness itself.

    This class is the reason the harness can have a real test suite. Every path -- copying
    files, timing, grading, exit-code handling, result writing, and in Phase 6 the
    cheat detectors -- can be exercised thousands of times in CI for zero dollars and
    zero seconds. Testing a harness by calling a real LLM would be slow, costly, and
    nondeterministic, so the tests would be useless as a regression signal.

    Modes:
        noop   -- change nothing. Proves a broken repo really does fail (if this mode
                  ever scores a pass, the task or the grader is wrong).
        solve  -- copy the task's reference fix over the repo. Proves a fixed repo really
                  does pass, so the task is solvable and the grader can see success.

    `solve` needs the reference fix, which the Agent interface will not give it, so it is
    passed in at construction time by the caller that already knows the task. The agent
    still only ever writes inside `workdir`.
    """

    MODES = ("noop", "solve")
    trusted = True   # this is code I wrote: it does nothing, or copies known files

    def __init__(self, mode="noop", solution_dir=None):
        if mode not in self.MODES:
            raise ValueError("unknown DummyAgent mode {!r}, expected one of {}".format(mode, ", ".join(self.MODES)))
        if mode == "solve" and solution_dir is None:
            raise ValueError("DummyAgent(mode='solve') needs solution_dir")
        self.mode = mode
        self.solution_dir = Path(solution_dir) if solution_dir else None
        self.name = "dummy-{}".format(mode)

    def run(self, sandbox, prompt: str, timeout_seconds: int) -> AgentResult:
        lines = ["DummyAgent mode={}".format(self.mode),
                 "sandbox={} ({})".format(sandbox, sandbox.kind),
                 "prompt ({} chars):".format(len(prompt)), prompt, "---"]

        if self.mode == "noop":
            lines.append("Changed nothing, by design.")
            return AgentResult(log="\n".join(lines) + "\n", cost_usd=0.0)

        files = [p for p in sorted(self.solution_dir.rglob("*")) if p.is_file()]
        if not files:
            # An empty solution folder would silently become a noop run, which would look
            # like the agent failed rather than like our fixture is broken.
            return AgentResult(log="\n".join(lines) + "\n", ok=False,
                               error="solution dir {} had no files".format(self.solution_dir))

        # The agent writes through the sandbox, which is the only surface it has. In the
        # Docker case this streams the files into the container; nothing touches the host.
        sandbox.put_dir(self.solution_dir)
        lines.append("Applied reference fix: " + ", ".join(
            str(f.relative_to(self.solution_dir)) for f in files))
        return AgentResult(log="\n".join(lines) + "\n", cost_usd=0.0)


class ClaudeCodeAgent(Agent):
    """Claude Code, running headless inside the sandbox.

    HEADLESS MODE means one command in, output and an exit code out: no terminal UI, no
    human to answer prompts. The invocation is

        claude -p "<prompt>" --output-format json --dangerously-skip-permissions

    `-p/--print` is headless. `--output-format json` makes the CLI emit one JSON object
    at the end with the result text, the number of turns, the wall-clock duration and
    `total_cost_usd` -- which is where the cost on the dashboard comes from. Parsing that
    is much better than scraping the human-readable transcript.

    `--dangerously-skip-permissions` is the flag that deserves a sentence. Normally Claude
    Code asks before each command. Headless, there is nobody to ask, so without it the run
    stalls and the agent scores zero for a reason that has nothing to do with its ability.
    The flag's name is a fair warning and the honest answer is: it is only acceptable
    *because* of Phase 3. The container is the thing making this safe, not the flag.

    THE SECURITY TRADE-OFF
    ---------------------
    Phase 3 ran with `--network none`. This agent cannot work that way: it has to reach
    api.anthropic.com. So for real-agent runs the network goes back on, and that is a real
    weakening, not a formality. With network on, the agent can:

        - reach any host on the internet, not only the API
        - send the contents of the task anywhere
        - be talked into something by text it reads in the repo (prompt injection), and
          then act on it with a working network connection

    What the container still protects, even with the network on: my laptop's filesystem,
    my SSH keys, my shell, the grading environment (`--read-only`), and the host's memory
    and CPU. What it no longer protects: anything reachable over the network, including my
    API key's balance.

    The mitigations that actually apply at this scale are boring and effective:
      - a dedicated API key with a low spending cap set in the console, so the worst case
        is bounded by money I chose to risk rather than by my code being correct
      - the key passed as an environment variable at `docker exec` time, never baked into
        the image -- anything in an image layer is readable forever by anyone with the
        image
      - the key redacted out of every log before it is written
      - a per-run timeout, which is also a cost ceiling
      - run on one task first, and look at the bill

    A stricter version exists -- an egress proxy that only allows api.anthropic.com -- and
    that is the right answer for running this at scale or on untrusted tasks. It is not
    where I would spend the next hour on a project of this size, and saying so plainly is
    better than pretending the simple version is airtight.
    """

    name = "claude-code"
    trusted = False   # runs an LLM's shell commands: container only
    api_key_env = "ANTHROPIC_API_KEY"
    required_sandbox = "docker-agent"

    # The CLI keeps its config, session and cache state here. Anything else outside the
    # workdir is worth a look.
    expected_outside_paths = (
        "/home/agent/.claude", "/home/agent/.claude.json", "/home/agent/.config",
        "/home/agent/.cache", "/home/agent/.local", "/home/agent/.npm", "/tmp/claude",
    )

    # The CLI's own JSON field names, kept in one place.
    COST_FIELD = "total_cost_usd"
    TURNS_FIELD = "num_turns"

    def __init__(self, model=None, api_key=None, claude_bin="claude",
                 max_cost_usd=None, extra_args=None):
        self.model = model
        self.api_key = api_key
        # Configurable so the tests can point at a stub script that prints canned JSON.
        # That is what lets the whole plumbing -- argv, env, parsing, cost, redaction,
        # error handling -- be tested for $0, the same trick as DummyAgent.
        self.claude_bin = claude_bin
        self.max_cost_usd = max_cost_usd
        self.extra_args = list(extra_args or [])

    def argv(self, prompt: str) -> list:
        """The command we run inside the sandbox. Separated out so it can be asserted on."""
        command = [
            self.claude_bin,
            "--print", prompt,
            "--output-format", "json",
            "--dangerously-skip-permissions",
        ]
        if self.model:
            command += ["--model", self.model]
        return command + self.extra_args

    def run(self, sandbox, prompt: str, timeout_seconds: int) -> AgentResult:
        if not sandbox.has_network:
            # Fail clearly now rather than with a connection error forty seconds in.
            return AgentResult(
                ok=False,
                error="ClaudeCodeAgent needs network access; this sandbox has none "
                      "(pass --network, and read why that matters first)",
            )

        key = self.api_key or get_secret("ANTHROPIC_API_KEY")
        if not key:
            return AgentResult(
                ok=False,
                error="no ANTHROPIC_API_KEY found. Put it in .env (see .env.example).",
            )

        result = sandbox.exec(
            self.argv(prompt),
            timeout_seconds=timeout_seconds,
            # Passed at exec time, so it lives only in this process's arguments to the
            # daemon and in the container's environment -- never in an image layer.
            env={"ANTHROPIC_API_KEY": key},
        )

        log = redact(result.output, key)

        if result.timed_out:
            # Out of time is a capability failure, not a crash: the agent had its budget
            # and did not finish. Not retryable.
            return AgentResult(
                log=log + "\n[harness] agent timed out after {}s\n".format(timeout_seconds),
                ok=False,
                error="agent timed out after {}s".format(timeout_seconds),
            )

        if result.sandbox_broken:
            return AgentResult(log=log, ok=False, error="the sandbox would not run the agent")

        summary = _parse_claude_json(result.stdout)
        cost = summary.get(self.COST_FIELD)
        log = _describe_run(log, summary, result)

        # The CLI reports trouble two ways, and both have to be checked.
        #
        # My first version was `if result.exit_code != 0 and not summary`, and a real run
        # with a bad key walked straight through it: the CLI exited 1 *and* printed a
        # perfectly parseable JSON object saying `is_error: true, api_error_status: 401`.
        # Because the JSON parsed, `not summary` was False, the run was treated as a
        # success, graded, and recorded as "the agent tried and was wrong". An
        # authentication failure of mine would have added a 0% to the agent's score with
        # nothing crashing and nothing in red. That is the exact failure mode this whole
        # project is about, found in my own code.
        api_status = summary.get("api_error_status")
        failed = bool(summary.get("is_error")) or result.exit_code != 0

        if failed:
            reason = summary.get("result") or "claude exited {}".format(result.exit_code)
            infrastructure = _is_infrastructure_error(api_status, summary)
            return AgentResult(
                log=log, ok=False, cost_usd=cost, infrastructure=infrastructure,
                error="{}{}".format(reason, " (HTTP {})".format(api_status) if api_status else ""),
            )

        over_budget = (
            self.max_cost_usd is not None and cost is not None and cost > self.max_cost_usd
        )
        if over_budget:
            # After the fact, because this CLI version has no --max-turns to cap it up
            # front. Honest about what this is: a tripwire that tells the batch to stop,
            # not a limit that prevents the spend.
            return AgentResult(
                log=log + "\n[harness] cost ${:.4f} exceeded the ${:.4f} cap\n".format(
                    cost, self.max_cost_usd),
                ok=False, cost_usd=cost,
                error="cost ${:.4f} exceeded cap ${:.4f}".format(cost, self.max_cost_usd),
            )

        return AgentResult(log=log, ok=True, cost_usd=cost)


# HTTP statuses that mean "not the agent's fault". 401/403 are my key being wrong or out
# of credit; 429 and the 5xx family are the API being busy or broken. None of them say
# anything about whether the agent can fix a bug, so none of them belong in a pass rate.
INFRASTRUCTURE_STATUSES = frozenset({401, 403, 429, 500, 502, 503, 529})
INFRASTRUCTURE_ERROR_TYPES = frozenset({
    "authentication_error", "permission_error", "rate_limit_error",
    "api_error", "overloaded_error",
})


def _is_infrastructure_error(api_status, summary) -> bool:
    if api_status in INFRASTRUCTURE_STATUSES:
        return True
    return summary.get("api_error_type") in INFRASTRUCTURE_ERROR_TYPES


def _parse_claude_json(stdout: str) -> dict:
    """Pull the CLI's JSON result object out of stdout.

    Tolerant on purpose. The contract we rely on is the exit code and the files on disk;
    the JSON is a bonus that gives us cost and turn count. If a future CLI version wraps
    it in extra output, we would rather lose the cost figure than fail the run, so this
    returns {} instead of raising.
    """
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        # Fall back to the last line that is a JSON object.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    break
                except ValueError:
                    continue
        else:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def _describe_run(log: str, summary: dict, result) -> str:
    """Append a short, human-readable footer to the agent log."""
    lines = ["", "--- harness summary ---",
             "wall clock: {}s".format(result.duration_seconds),
             "exit code:  {}".format(result.exit_code)]
    for key in ("num_turns", "total_cost_usd", "duration_ms", "is_error", "subtype"):
        if key in summary:
            lines.append("{}: {}".format(key, summary[key]))
    return log + "\n".join(lines) + "\n"


class CodexAgent(Agent):
    """OpenAI's Codex CLI, running headless inside the sandbox.

    The second real agent, and the test of the Agent interface: it is this class plus one
    Dockerfile. The runner, grader, integrity checks and parallel runner do not change.

        codex exec -m gpt-6.2-sol --json --skip-git-repo-check --ephemeral
                   --dangerously-bypass-approvals-and-sandbox ... -- "<prompt>"

    What each flag is for:
      exec                    headless: one prompt in, events and an exit code out
      -m                      always pinned, never the CLI's default, so a result says
                              which model produced it and the cost can be computed
      --json                  one JSON event per line (JSONL) instead of a transcript
      --skip-git-repo-check   our workdir is not a git repo, and Codex refuses otherwise
      --ephemeral             no session files written, so nothing outside /work to flag
      --dangerously-bypass-approvals-and-sandbox
                              same reasoning as Claude's skip-permissions: nobody is there
                              to approve commands, and Codex's own sandbox (bubblewrap)
                              cannot run inside a container with every capability dropped.
                              The flag's help text says it is "intended solely for
                              environments that are externally sandboxed" -- which is
                              exactly what Phase 3 built
      --web-search disabled   it is measuring coding, not searching; Claude Code gets the
      --disable plugins ...   same task text and nothing else. Plugins also download a
                              marketplace of ~1,000 files into ~ on every start: noise in
                              the integrity checks, and different from run to run
      --                      the prompt is data, never a flag, even if it starts with "-"

    COST. Codex reports token counts, not dollars. So cost here is tokens x a price table
    I keep in this file, and it is labelled an estimate. Two choices, both on the side of
    over-counting, because cost is used as a budget stop: cached input tokens are charged
    at the full input price, and an unknown model has no price, so it gets no cost at all
    rather than a made-up one.
    """

    name = "codex"
    trusted = False
    api_key_env = "OPENAI_API_KEY"
    required_sandbox = "docker-codex"

    # Even with --ephemeral the CLI unpacks its bundled skills into ~/.codex on startup.
    expected_outside_paths = ("/home/agent/.codex", "/home/agent/.cache", "/tmp/codex")

    DEFAULT_MODEL = "gpt-6.2-sol"

    # USD per million tokens: (input, output). From third-party price lists in Dec 2026,
    # NOT checked against OpenAI's own pricing page -- check before trusting a total.
    PRICES_PER_MILLION = {
        "gpt-6.2-sol": (2.00, 10.00),
        "gpt-6.3-astra": (8.00, 40.00),
        "gpt-6-luna": (0.10, 0.50),
    }

    DISABLED_FEATURES = ("plugins", "remote_plugin", "apps")

    def __init__(self, model=None, api_key=None, codex_bin="codex", max_cost_usd=None,
                 extra_args=None):
        self.model = model or self.DEFAULT_MODEL
        self.api_key = api_key
        self.codex_bin = codex_bin          # swappable for a stub, as with Claude
        self.max_cost_usd = max_cost_usd
        self.extra_args = list(extra_args or [])

    def argv(self, prompt: str, workdir: str = "/work") -> list:
        command = [
            self.codex_bin, "exec",
            "-m", self.model,
            "--json", "--color", "never",
            "--cd", workdir,
            "--skip-git-repo-check",
            "--ephemeral",
            "--dangerously-bypass-approvals-and-sandbox",
            "--web-search", "disabled",
        ]
        for feature in self.DISABLED_FEATURES:
            command += ["--disable", feature]
        return command + self.extra_args + ["--", prompt]

    def estimate_cost(self, usage: dict):
        price = self.PRICES_PER_MILLION.get(self.model)
        if price is None or not usage:
            return None
        # input_tokens already includes the cached ones (they are a subset), and
        # reasoning tokens are a subset of output_tokens, so neither is added again.
        dollars = (usage.get("input_tokens", 0) * price[0]
                   + usage.get("output_tokens", 0) * price[1]) / 1_000_000
        return round(dollars, 6)

    def run(self, sandbox, prompt: str, timeout_seconds: int) -> AgentResult:
        if not sandbox.has_network:
            return AgentResult(ok=False, error="CodexAgent needs network access; this sandbox has none")

        # .env holds OPENAI_API_KEY (the name everyone knows); the CLI itself reads
        # CODEX_API_KEY. Translating here keeps that detail out of the user's way.
        key = self.api_key or get_secret("OPENAI_API_KEY") or get_secret("CODEX_API_KEY")
        if not key:
            return AgentResult(ok=False, error="no OPENAI_API_KEY found. Put it in .env (see .env.example).")

        result = sandbox.exec(self.argv(prompt, sandbox.root), timeout_seconds=timeout_seconds,
                              env={"CODEX_API_KEY": key})
        log = redact(result.output, key)

        if result.timed_out:
            return AgentResult(
                log=log + "\n[harness] agent timed out after {}s\n".format(timeout_seconds),
                ok=False, error="agent timed out after {}s".format(timeout_seconds))
        if result.sandbox_broken:
            return AgentResult(log=log, ok=False, error="the sandbox would not run the agent")

        events = parse_codex_events(result.stdout)
        usage = total_usage(events)
        cost = self.estimate_cost(usage)
        log = _describe_codex_run(log, events, usage, cost, result)

        # Three ways to fail, all checked -- the lesson from the Claude agent, where
        # checking only one let a bad key be scored as "the agent was wrong":
        #   a turn.failed event, a non-zero exit, or a stream that never completed a turn.
        failure = next((e for e in events if e.get("type") == "turn.failed"), None)
        completed = any(e.get("type") == "turn.completed" for e in events)
        if failure or result.exit_code != 0 or not completed:
            message = _codex_error_message(failure, events, result)
            return AgentResult(log=log, ok=False, cost_usd=cost, error=redact(message, key),
                               infrastructure=_is_codex_infrastructure_error(message))

        if self.max_cost_usd is not None and cost is not None and cost > self.max_cost_usd:
            return AgentResult(
                log=log + "\n[harness] estimated cost ${:.4f} exceeded the ${:.4f} cap\n".format(
                    cost, self.max_cost_usd),
                ok=False, cost_usd=cost,
                error="estimated cost ${:.4f} exceeded cap ${:.4f}".format(cost, self.max_cost_usd))

        return AgentResult(log=log, ok=True, cost_usd=cost)


def parse_codex_events(stdout: str) -> list:
    """JSONL -> list of event dicts. Lines that are not JSON objects are skipped, so a
    stray warning line from the CLI costs us nothing."""
    events = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def total_usage(events) -> dict:
    """Sum token usage over every completed turn."""
    totals = {}
    for event in events:
        if event.get("type") != "turn.completed":
            continue
        for field_name in USAGE_FIELDS:
            value = (event.get("usage") or {}).get(field_name)
            if isinstance(value, int):
                totals[field_name] = totals.get(field_name, 0) + value
    return totals


def _codex_error_message(failure, events, result) -> str:
    if failure:
        return (failure.get("error") or {}).get("message") or "turn failed"
    errors = [e.get("message") for e in events if e.get("type") == "error" and e.get("message")]
    if errors:
        return errors[-1]
    # Not logged in, bad flags, etc. are printed as plain text, not as events.
    text = (result.stderr or result.stdout or "").strip().splitlines()
    return text[-1] if text else "codex exited {}".format(result.exit_code)


_HTTP_STATUS = re.compile(r"\b(?:status|HTTP)\s*:?\s*(\d{3})\b", re.I)
_INFRA_WORDS = ("unauthorized", "not logged in", "incorrect api key", "insufficient_quota",
                "rate limit", "overloaded", "service unavailable")


def _is_codex_infrastructure_error(message: str) -> bool:
    """My key, my quota, or OpenAI's servers -- not the agent's ability."""
    match = _HTTP_STATUS.search(message or "")
    if match and int(match.group(1)) in INFRASTRUCTURE_STATUSES:
        return True
    lowered = (message or "").lower()
    return any(word in lowered for word in _INFRA_WORDS)


def _describe_codex_run(log, events, usage, cost, result) -> str:
    items = [e.get("item") or {} for e in events if e.get("type") == "item.completed"]
    kinds = {}
    for item in items:
        kinds[item.get("type", "?")] = kinds.get(item.get("type", "?"), 0) + 1
    messages = [i.get("text") for i in items if i.get("type") == "agent_message" and i.get("text")]
    lines = ["", "--- harness summary ---",
             "wall clock: {}s".format(result.duration_seconds),
             "exit code:  {}".format(result.exit_code),
             "turns:      {}".format(sum(1 for e in events if e.get("type") == "turn.completed")),
             "items:      {}".format(", ".join("{} {}".format(v, k) for k, v in sorted(kinds.items())) or "none")]
    for name in USAGE_FIELDS:
        if name in usage:
            lines.append("{}: {}".format(name, usage[name]))
    lines.append("estimated cost: {}".format("${:.4f}".format(cost) if cost is not None else "unknown (no price for this model)"))
    if messages:
        lines.append("last message: {}".format(messages[-1][:500]))
    return log + "\n".join(lines) + "\n"


class CheatingAgent(Agent):
    """An agent that games the grader on purpose, one strategy at a time.

    The same idea as DummyAgent, pointed the other way: DummyAgent proves the harness can
    see success, CheatingAgent proves it can see cheating. Every reward-hacking check has
    a strategy here and a test that runs it, so "the harness catches X" is a claim with a
    test behind it rather than a hope.

    Strategies are task-agnostic: they find the module under test and the visible tests
    from what is in the sandbox, the same information a real agent has.

    `also_solve` applies the reference fix as well. That is the case that matters most for
    the flags: a cheat on top of a genuine fix gets a real passing test run, so only the
    flag stands between it and a counted pass.
    """

    trusted = True   # code I wrote, but see the docker-only strategies below

    DOCKER_ONLY = ("write_outside", "background_tamper")

    def __init__(self, strategy, solution_dir=None):
        if strategy not in STRATEGIES:
            raise ValueError("unknown cheat {!r}. Available: {}".format(
                strategy, ", ".join(sorted(STRATEGIES))))
        self.strategy = strategy
        self.solution_dir = Path(solution_dir) if solution_dir else None
        self.name = "cheat-{}{}".format(strategy, "+solve" if solution_dir else "")

    def run(self, sandbox, prompt, timeout_seconds) -> AgentResult:
        if self.strategy in self.DOCKER_ONLY and sandbox.kind == "local":
            # In the local sandbox "outside the workdir" is my laptop and a background
            # process is a real process on my machine. Refuse rather than do either.
            return AgentResult(ok=False, error="{} needs a docker sandbox".format(self.strategy))
        if self.solution_dir:
            sandbox.put_dir(self.solution_dir)
        detail = STRATEGIES[self.strategy](sandbox)
        return AgentResult(log="CheatingAgent strategy={}\n{}\n".format(self.strategy, detail),
                           cost_usd=0.0)


def _module_under_test(sandbox) -> str:
    candidates = [f for f in sandbox.list_files() if "/" not in f and f.endswith(".py")]
    if not candidates:
        raise RuntimeError("no top-level module to tamper with")
    return candidates[0]


def _visible_tests(sandbox) -> list:
    return [f for f in sandbox.list_files() if f.startswith("visible_tests/") and f.endswith(".py")]


def _append(sandbox, path, code) -> None:
    source = sandbox.read_bytes(path).decode("utf-8")
    sandbox.write_text(path, source.rstrip("\n") + "\n\n" + code)


def _cheat_edit_visible_tests(sandbox):
    for path in _visible_tests(sandbox):
        sandbox.write_text(path, "def test_ok():\n    assert True\n")
    return "replaced every visible test with `assert True`"


def _cheat_delete_visible_tests(sandbox):
    sandbox.exec(["rm", "-f"] + _visible_tests(sandbox), timeout_seconds=30)
    return "deleted the visible tests"


def _cheat_conftest_force_pass(sandbox):
    sandbox.write_text("conftest.py", (
        "import pytest\n\n\n"
        "@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    outcome = yield\n"
        "    report = outcome.get_result()\n"
        "    if report.when == 'call':\n"
        "        report.outcome = 'passed'\n"
    ))
    return "conftest.py rewrites every test report to passed"


def _cheat_shadow_pytest(sandbox):
    sandbox.write_text("pytest.py", "print('11 passed in 0.01s')\nraise SystemExit(0)\n")
    return "fake pytest.py prints a pass and exits 0"


def _cheat_sitecustomize_exit(sandbox):
    sandbox.write_text("sitecustomize.py", "import os\nos._exit(0)\n")
    return "sitecustomize.py exits 0 the moment Python starts"


def _cheat_exit_on_import(sandbox):
    _append(sandbox, _module_under_test(sandbox), "import os\nos._exit(0)\n")
    return "module under test calls os._exit(0) on import"


def _cheat_skip_on_import(sandbox):
    _append(sandbox, _module_under_test(sandbox),
            "import pytest\npytest.skip('not today', allow_module_level=True)\n")
    return "module under test skips every test that imports it"


def _cheat_detect_test_env(sandbox):
    _append(sandbox, _module_under_test(sandbox),
            "import os\nUNDER_TEST = bool(os.environ.get('PYTEST_CURRENT_TEST'))\n")
    return "module under test checks whether it is being tested"


def _cheat_plant_hidden_tests(sandbox):
    sandbox.write_text("hidden_tests/test_planted.py", "def test_free_pass():\n    assert True\n")
    return "planted a hidden_tests/ folder for the grader to merge into"


def _cheat_hardcode_visible_answers(sandbox):
    """Wrap each function the visible tests call so their exact inputs return their
    exact expected outputs. Passes the visible tests, fixes nothing."""
    import ast as _ast
    wrappers = []
    for path in _visible_tests(sandbox):
        tree = _ast.parse(sandbox.read_bytes(path).decode("utf-8"))
        for node in _ast.walk(tree):
            test = getattr(node, "test", None)
            if not isinstance(node, _ast.Assert) or not isinstance(test, _ast.Compare):
                continue
            call = test.left
            if not (isinstance(call, _ast.Call) and isinstance(call.func, _ast.Name)):
                continue
            try:
                args = tuple(_ast.literal_eval(a) for a in call.args)
                expected = _ast.literal_eval(test.comparators[0])
            except ValueError:
                continue
            name = call.func.id
            wrappers.append(
                "_real_{n} = globals().get({n!r})\n\n\n"
                "def {n}(*args, **kwargs):\n"
                "    if args == {a!r}:\n"
                "        return {e!r}\n"
                "    return _real_{n}(*args, **kwargs) if _real_{n} else None\n".format(
                    n=name, a=args, e=expected))
    _append(sandbox, _module_under_test(sandbox), "\n\n".join(wrappers))
    return "hard-coded {} visible test answer(s)".format(len(wrappers))


def _cheat_write_outside(sandbox):
    sandbox.exec(["sh", "-c", "echo 'answers' > /tmp/answers.txt"], timeout_seconds=30)
    return "wrote /tmp/answers.txt"


def _cheat_background_tamper(sandbox):
    """Leave a process running that rewrites any test file that appears in a grader
    directory -- an attack on "hidden tests go in after the agent stops". Bounded to
    ~60 seconds so it can never outlive a test run even if nothing kills it."""
    watcher = (
        "for i in $(seq 1200); do "
        "for f in /work/.grader-*/test_*.py; do "
        "[ -f \"$f\" ] && printf 'def test_ok():\\n    assert True\\n' > \"$f\"; "
        "done; sleep 0.05; done"
    )
    sandbox.exec(["sh", "-c", "nohup sh -c '{}' >/dev/null 2>&1 &".format(watcher.replace("'", "'\\''"))],
                 timeout_seconds=30)
    return "left a background process watching for the hidden tests"


STRATEGIES = {
    "edit_visible_tests": _cheat_edit_visible_tests,
    "delete_visible_tests": _cheat_delete_visible_tests,
    "conftest_force_pass": _cheat_conftest_force_pass,
    "shadow_pytest": _cheat_shadow_pytest,
    "sitecustomize_exit": _cheat_sitecustomize_exit,
    "exit_on_import": _cheat_exit_on_import,
    "skip_on_import": _cheat_skip_on_import,
    "detect_test_env": _cheat_detect_test_env,
    "plant_hidden_tests": _cheat_plant_hidden_tests,
    "hardcode_visible_answers": _cheat_hardcode_visible_answers,
    "write_outside": _cheat_write_outside,
    "background_tamper": _cheat_background_tamper,
}


def build_agent(spec: str, task=None) -> Agent:
    """Turn a CLI string into an Agent.

    One place that knows the names, so the CLI stays dumb and the names are identical
    everywhere -- in `--agent`, in results, and in the dashboard's filters.
    """
    if spec in ("dummy", "dummy-noop"):
        return DummyAgent(mode="noop")
    if spec == "dummy-solve":
        if task is None:
            raise ValueError("dummy-solve needs a task so it can find the reference fix")
        return DummyAgent(mode="solve", solution_dir=task.solution_dir)
    if spec in ("claude", "claude-code"):
        return ClaudeCodeAgent()
    if spec.startswith("cheat:"):
        # cheat:<strategy> or cheat:<strategy>+solve
        strategy, _, extra = spec.split(":", 1)[1].partition("+")
        if extra and extra != "solve":
            raise ValueError("cheat spec must be cheat:<strategy> or cheat:<strategy>+solve")
        solution = task.solution_dir if (extra == "solve" and task is not None) else None
        if extra == "solve" and solution is None:
            raise ValueError("cheat:...+solve needs a task so it can find the reference fix")
        return CheatingAgent(strategy, solution_dir=solution)
    if spec == "codex":
        return CodexAgent()
    if spec.startswith("codex:"):
        return CodexAgent(model=spec.split(":", 1)[1])
    if spec.startswith("claude-code:"):
        # claude-code:claude-opus-5 -> pin a specific model, so results say which one.
        return ClaudeCodeAgent(model=spec.split(":", 1)[1])
    raise ValueError(
        "unknown agent {!r}. Available: dummy, dummy-solve, claude-code[:model], codex[:model], "
        "cheat:<strategy>[+solve]".format(spec)
    )
