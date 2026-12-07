# KNOWLEDGE.md — Coding Agent Eval Harness

My study guide. One section per phase, plus a pitch and glossary at the top.

---

## 60-second pitch

I built an evaluation harness that measures how well AI coding agents actually fix code.

Each **task** is a tiny Python repo with a real defect, a prompt describing the symptom, and a
set of **hidden tests** the agent never sees. The harness copies the repo into an isolated
Docker container with CPU, memory, and wall-clock limits, hands it to an agent (a free dummy
agent for testing the harness itself, or Claude Code running headless for real measurements),
and lets the agent edit files and run commands however it wants. When the agent stops, the
harness copies the hidden tests in and runs pytest. Pass or fail becomes the score.

Two parts I care most about. First, **isolation**: the agent executes arbitrary shell commands,
so every attempt is a throwaway container with no privileges and tight resource caps, torn down
even if the run crashes. Second, **reward-hacking detection**: an agent that edits the visible
tests, hard-codes expected outputs, or writes outside the repo has gamed the grader rather than
fixed the bug, so I hash the test files before and after each run, flag suspicious edits, and
prove with tests that each check catches a deliberately cheating dummy agent.

Results go to Postgres through SQLAlchemy, are served by a FastAPI REST API, and are shown in a
React + TypeScript dashboard: pass rate by agent and task, cost, runtime, and a per-run detail
page with the agent's full log, the test output, and any cheating flags. A job queue and worker
pool run N attempts in parallel, with retries for infrastructure failures only — never for a
wrong answer, because retrying a wrong answer until it passes is me reward-hacking my own
benchmark.

The short version of what I learned: measuring an agent is mostly a systems problem, not an AI
problem. The hard parts were isolation, cleanup, idempotency, and not fooling myself.

---

## Glossary

Terms defined the first time they come up, collected here for revision.

**Image** — a read-only, layered template of a filesystem plus default settings (what to run,
which environment variables, which working directory). Think "class". An image for us contains
Python 3.11 and pytest, already installed, so a run doesn't pay installation cost.

**Container** — a running (or stopped) instance of an image, with its own isolated process list,
filesystem view, and network namespace. Think "object". Containers get a thin writable layer on
top of the image, so writes inside a container do not change the image, and throwing the
container away throws those writes away.

**Sandbox** — any environment that contains untrusted code so it can't damage or read things
outside itself. Our sandbox is one container per attempt: no access to my laptop's files, a
memory cap, a CPU cap, a time limit, and nothing worth stealing inside it.

**Job queue** — a list of units of work waiting to be done, which producers add to and consumers
take from. Ours holds "run task T with agent A, attempt number k". A queue decouples *deciding*
what to run from *running* it, which is what makes parallelism and retries straightforward.

**Worker pool** — a fixed number of workers (threads or processes) that loop forever taking jobs
off the queue and doing them. Fixed is the point: it caps how many containers exist at once, so
20,000 queued attempts don't melt the machine. `--workers 4` means at most 4 attempts in flight.

**Concurrency vs parallelism** — concurrency is *managing* several things in progress at once;
parallelism is *executing* several things at the same instant on different cores. Our workers
are mostly asleep waiting on Docker, so plain threads give us real throughput even though
Python's GIL prevents parallel Python bytecode. The actual parallel work happens in containers,
which are separate OS processes.

**Idempotent** — an operation you can perform more than once with the same effect as performing
it once. Writing a result keyed by a unique `run_id` is idempotent; appending a row is not. This
matters because a retried or resumed run must not double-count in the pass rate.

**REST API** — an HTTP interface where URLs name resources (`/runs`, `/runs/{id}`) and HTTP verbs
name the action (GET to read, POST to create), returning JSON. "REST" buys us something concrete:
the dashboard is just another client, and I can test every endpoint with curl.

**ORM (object-relational mapper)** — a library that maps database rows to Python objects, so I
write `session.query(Run).filter(...)` instead of SQL strings. SQLAlchemy is ours. The win is
type-checked, composable queries and no hand-built string concatenation; the cost is that you
must still know what SQL it emits, or you write accidentally slow code.

**Eval (evaluation)** — a repeatable measurement of a model or agent's capability: a fixed set of
tasks, an automatic grader, and a score. The value of an eval is entirely in whether the score
means what you think it means, which is why hidden tests and cheat detection exist.

**Reward hacking** — scoring well on the measurement without doing the thing the measurement was
meant to measure. Here: editing the tests, hard-coding the expected output, deleting the failing
assertion, or writing a `conftest.py` that skips tests. The agent isn't being malicious; it's
optimizing exactly what we asked for, which is the lesson.

**Headless mode** — running an interactive tool non-interactively: one command in, output to
stdout, exit code at the end, no terminal UI and no human to answer prompts. That's how Claude
Code runs inside our container.

**Hidden tests** — the graded tests, kept out of the agent's reach and copied into the container
only after the agent has stopped. If the agent could read them, it could satisfy them without
fixing the bug; if it could write them, it could make them pass trivially.

**pass@k** — the probability that at least one of k independent attempts succeeds. Agents are
nondeterministic, so one attempt per task measures luck as much as skill; running k attempts and
reporting both pass@1 and pass@k is the honest version.

**Exit code** — the integer a process returns when it ends; 0 means success by convention. pytest
returns 0 if everything passed, 1 if tests failed, and other codes for internal errors — so the
grader must distinguish "the code is wrong" from "the harness is broken".

---

## Phase sections

_(Added as we complete each phase: What we built · How it works · Key concepts ·
Decisions and trade-offs · Likely interview questions · Explain it yourself.)_
