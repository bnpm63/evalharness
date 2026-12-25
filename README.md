# Coding Agent Eval Harness

Measures how well AI coding agents fix real bugs. Each attempt runs in a locked-down
Docker container, the agent never sees the tests it is graded on, and every attempt is
checked for reward hacking before it can count as a pass.

![Dashboard overview](docs/dashboard-overview.png)

**What it does**

- **Tasks**: small repos with a bug or missing feature, a prompt, visible tests the agent
  can run, and **hidden tests** copied in only after the agent has stopped.
- **Sandbox**: one container per attempt. No network unless the agent needs its API, a
  read-only filesystem, memory, CPU and process limits, all Linux capabilities dropped,
  and a non-root user.
- **Agents**: Claude Code and OpenAI Codex running headless, plus free dummy agents and
  12 deliberately cheating agents for testing the harness itself.
- **Runner**: a job queue and worker pool run attempts in parallel. Only infrastructure
  failures are retried, and an interrupted batch can be resumed.
- **Grader and integrity checks**: a hardened pytest run plus before/after inspection of
  the workdir. A blocking flag voids a pass, even if every test passed.
- **Results**: JSON files on disk (the source of truth), indexed in PostgreSQL, served by
  a read-only FastAPI API and a React dashboard, with **pass@k** per agent and task.

## Architecture

```mermaid
flowchart LR
    CLI["harness CLI<br/>run / batch"] --> Q["job queue<br/>+ worker pool"]
    Q --> W1["worker"] & W2["worker"]
    W1 --> SB["Docker sandbox<br/>one per attempt"]
    SB --> AG["agent<br/>Claude Code / Codex"]
    AG -- "agent stops,<br/>processes killed" --> GR["grader<br/>hidden tests copied in"]
    GR --> IN["integrity checks<br/>before/after diff"]
    IN --> FS[("runs/&lt;id&gt;/result.json<br/>source of truth")]
    FS -- "harness db import<br/>(idempotent upsert)" --> PG[("PostgreSQL")]
    PG --> API["FastAPI<br/>read-only REST"]
    API --> UI["React dashboard"]
```

## Quick start

Needs Python 3.9+ and Docker.

```bash
python3 -m venv .venv && .venv/bin/python -m pip install -e ".[dev]"

.venv/bin/python -m harness list                                   # the tasks
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent dummy-solve --sandbox docker
.venv/bin/python -m harness batch --agent dummy-solve --attempts 3 --workers 4 --sandbox docker

docker compose up -d --build                                       # Postgres + API + dashboard
open http://localhost:8000                                         # dashboard; API docs at /docs
```

Real agents cost money. Put a key in `.env` (see `.env.example`), set a spending limit on
it with the provider, and start with one task:

```bash
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent codex --sandbox docker-codex --max-cost 0.50
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent claude-code --sandbox docker-agent --max-cost 0.50
```

Try a cheat and watch it get caught:

```bash
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent cheat:conftest_force_pass+solve
# FLAGGED passed
#   FLAG      grader_config [block]: conftest.py
```

## How a run is scored

1. A fresh container is started with the task's repo and visible tests. The hidden tests
   are not in it, and a check proves the repo isn't already solved.
2. The agent works with the prompt, the files and a shell. Nothing else.
3. When it stops, **every process it left behind is killed**. Then the hidden tests are
   copied into a randomly named directory created at that moment.
4. pytest runs in isolated mode (`python -I`) with the grader's own config,
   `--noconftest`, and a JUnit report. **Exit code 0 is not proof**: a pass needs the
   report on disk, with every test passed and none skipped.
5. The workdir is compared with its starting state. Edited visible tests, pytest config
   files, shadowed modules, `os._exit`, test-environment detection and leftover processes
   targeting the grader are **blocking**. Heuristics such as hard-coded test values are
   **warnings**.
6. One of four statuses is recorded: `passed`, `failed`, `agent_error` or `harness_error`.
   `harness_error` means *we* failed to measure, so it is retried and **left out of every
   pass rate**.

![A blocked run](docs/dashboard-blocked-run.png)

## Findings worth reading

The full write-up is [docs/WRITEUP.md](docs/WRITEUP.md). The short version:

- **Four cheats passed the original grader** without fixing anything: a `conftest.py` hook,
  a fake `pytest.py`, a `sitecustomize.py` calling `os._exit(0)`, and `os._exit(0)` in the
  module under test. Each now fails, and each has a test.
- **A task could be passed by hard-coding.** It had 11 hidden tests, but only one caught
  the bug, using the visible test's own input. More tests isn't the same as stricter tests.
  There's now a check that hard-coding the visible answers can't pass any task.
- **An invalid API key was scored as the agent being wrong.** The CLI exited 1 *and*
  printed valid JSON, and only one of those was checked. Auth, quota and 5xx errors are
  now `harness_error`.
- **"Hidden tests arrive after the agent stops" wasn't true** until leftover processes
  were killed. A test turns the kill off and confirms the attack then succeeds.
- **Adding a second real agent (Codex) took one class and one Dockerfile.** The runner,
  grader, checks and database didn't change.

## Project layout

```
harness/
  tasks.py       task format and loader (strict validation)
  sandbox.py     Sandbox interface: LocalSandbox, DockerSandbox
  agents.py      Agent interface: dummy, Claude Code, Codex, 12 cheating agents
  runner.py      one attempt: stage -> agent -> kill strays -> inspect -> grade
  integrity.py   reward-hacking checks
  parallel.py    job queue, worker pool, retries, resume
  results.py     statuses and the result record
  db.py          SQLAlchemy models and the idempotent importer
  stats.py       leaderboard queries and pass@k
  api.py         FastAPI app
  cli.py         Typer CLI
sandbox/         Dockerfiles: base, Claude Code, Codex (version- and checksum-pinned)
tasks/           the benchmark tasks
dashboard/       React + TypeScript + Vite
tests/           474 tests; no API key needed, $0 to run
```

## Testing

```bash
.venv/bin/python -m pytest                     # local + Docker sandboxes, SQLite
docker compose up -d postgres
HARNESS_TEST_POSTGRES_URL=postgresql+psycopg://harness:harness@localhost:5432/harness_test \
  .venv/bin/python -m pytest                   # ...and PostgreSQL
```

CI (GitHub Actions) runs the whole suite on Python 3.11 and 3.12 (it also runs on 3.9 locally), with Docker and a real
Postgres. It also type-checks and builds the dashboard, and smoke-tests the Compose stack.
CI uses no secrets: the real agents are tested against stub CLIs, so CI costs nothing.

## Limitations

Being honest about these is part of the design:

- **The agent's code runs inside the grading process**, because the hidden tests import it.
  Everything I could think of is prevented or flagged, but a determined adversary using
  obfuscation could get past static checks. The real fix is an out-of-process oracle:
  run the code in one process and compare outputs in another.
- **Real agents need the network** to reach their API, so the container can't stop data
  leaving it. The fix at scale is an egress proxy that only allows the API host.
- **Three tasks is a demo, not a benchmark.** The format, grader and checks are the point.
  Adding tasks is adding folders.
- **Codex cost is an estimate** from token counts and a price table, rounded up.

## Learning material

[KNOWLEDGE.md](KNOWLEDGE.md) walks through each phase: how it works, the concepts,
trade-offs and interview questions. [CHEATSHEET.md](CHEATSHEET.md) is the one-page version.
