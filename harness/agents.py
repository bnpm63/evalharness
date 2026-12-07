"""The agents we can put in front of a task.

One interface, several implementations. The runner never knows which agent it is driving,
which is the whole point: adding a competitor agent later is a new class in this file, not
a change to the runner, the grader, the database or the dashboard.

The interface is deliberately narrow -- here is a directory, here is a prompt, here is how
long you have. An agent gets no access to the task object, so it cannot reach
`hidden_tests/` or `solution/` even by accident. The only way to score is to change the
code in the directory it was given.
"""

from __future__ import annotations

import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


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


class Agent(ABC):
    """Base class for anything that can attempt a task.

    Subclasses set `name` (used in results, filters and the dashboard) and implement
    `run`. `run` must never raise for ordinary trouble -- it returns
    `AgentResult(ok=False, error=...)` instead, so one misbehaving agent cannot take down
    a worker that is managing other attempts.
    """

    name = "agent"

    @abstractmethod
    def run(self, workdir: Path, prompt: str, timeout_seconds: int) -> AgentResult:
        """Attempt the task in `workdir`, which the agent may freely edit."""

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

    def __init__(self, mode="noop", solution_dir=None):
        if mode not in self.MODES:
            raise ValueError("unknown DummyAgent mode {!r}, expected one of {}".format(mode, ", ".join(self.MODES)))
        if mode == "solve" and solution_dir is None:
            raise ValueError("DummyAgent(mode='solve') needs solution_dir")
        self.mode = mode
        self.solution_dir = Path(solution_dir) if solution_dir else None
        self.name = "dummy-{}".format(mode)

    def run(self, workdir: Path, prompt: str, timeout_seconds: int) -> AgentResult:
        workdir = Path(workdir)
        lines = ["DummyAgent mode={}".format(self.mode), "workdir={}".format(workdir),
                 "prompt ({} chars):".format(len(prompt)), prompt, "---"]

        if self.mode == "noop":
            lines.append("Changed nothing, by design.")
            return AgentResult(log="\n".join(lines) + "\n", cost_usd=0.0)

        copied = []
        for source in sorted(self.solution_dir.rglob("*")):
            if not source.is_file():
                continue
            target = workdir / source.relative_to(self.solution_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(str(target.relative_to(workdir)))

        if not copied:
            # An empty solution folder would silently become a noop run, which would look
            # like the agent failed rather than like our fixture is broken.
            return AgentResult(log="\n".join(lines) + "\n", ok=False,
                               error="solution dir {} had no files".format(self.solution_dir))

        lines.append("Applied reference fix: " + ", ".join(copied))
        return AgentResult(log="\n".join(lines) + "\n", cost_usd=0.0)


class ClaudeCodeAgent(Agent):
    """Claude Code in headless mode. Implemented in Phase 4.

    The stub exists now so the interface has a second implementation shaping it from the
    start. Designing an interface around one implementation usually produces an interface
    that only fits that one.
    """

    name = "claude-code"

    def __init__(self, model=None, max_cost_usd=None):
        self.model = model
        self.max_cost_usd = max_cost_usd

    def run(self, workdir: Path, prompt: str, timeout_seconds: int) -> AgentResult:
        raise NotImplementedError(
            "ClaudeCodeAgent arrives in Phase 4. Use --agent dummy or --agent dummy-solve for now."
        )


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
    raise ValueError(
        "unknown agent {!r}. Available: dummy, dummy-solve, claude-code".format(spec)
    )
