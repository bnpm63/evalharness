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
    if spec.startswith("claude-code:"):
        # claude-code:claude-opus-5 -> pin a specific model, so results say which one.
        return ClaudeCodeAgent(model=spec.split(":", 1)[1])
    raise ValueError(
        "unknown agent {!r}. Available: dummy, dummy-solve, claude-code".format(spec)
    )
