# Cheat sheet — skim this before an interview

Long version: `KNOWLEDGE.md`. This is the one page.

## The pitch (30 seconds)

A harness that measures how well AI coding agents fix real bugs. Each task is a small
Python repo with a defect, a prompt, and **hidden tests the agent never sees**. The
harness stages the repo in an isolated Docker container, lets the agent edit and run
whatever it wants, then — only after the agent stops — copies the hidden tests in and
runs pytest. Pass or fail is the score. Results go to Postgres, a FastAPI API, and a React
dashboard.

> **Closing line:** measuring an agent is mostly a systems problem, not an AI problem. The
> hard parts were isolation, cleanup, idempotency, and not fooling myself.

## The five steps of a run

```
1. stage    repo/ + visible_tests/ into a fresh sandbox
2. verify   no hidden test reachable; staged repo != reference fix
3. agent    agent edits and runs whatever it likes
4. grade    NOW copy hidden_tests/ in, run pytest
5. record   write runs/<run_id>/result.json, destroy the sandbox
```

Step 4's position is the benchmark's integrity. Step 5's teardown is in a `finally`.

## Nine decisions, nine sentences

1. **Hidden tests arrive after the agent stops.** Reading them → a fake pass; writing them
   → no signal at all.
2. **Four statuses, not a boolean** (`passed` / `failed` / `agent_error` / `harness_error`).
   Only `harness_error` is retried — retrying a wrong answer until it passes is reward
   hacking my own benchmark.
3. **Pass/fail comes from pytest's exit code**, never from parsing text. Exit 2 is a
   collection error (the agent's fault); exit 5 is *no tests collected* and must never
   read as success.
4. **`run_id` is minted before the work**, so `runs/<run_id>/result.json` is a path that
   overwrites — a retry stays one row.
5. **`PYTHONPATH`, not a root `conftest.py`** — a `conftest.py` is a file the agent could
   edit to change how its own grading runs.
6. **Grading runs in a subprocess** — an infinite loop in the agent's fix must not wedge
   the harness.
7. **One throwaway container per attempt** — the agent runs arbitrary shell commands by
   design, so everything inside is disposable and everything outside unreachable.
8. **Execution is an interface** (`LocalSandbox` fast/unsafe, `DockerSandbox` safe) with a
   fixture that runs the key tests in both, so they cannot drift.
9. **`DummyAgent` carries the test suite** — free, instant, deterministic, so all 474 tests
   cost $0 (about 2.5 minutes with the Docker ones, seconds without).

## Docker flags, ranked by what they protect

| Flag | Stops |
| --- | --- |
| `--read-only` | **The agent patching pytest to make every test pass.** Protects the *result*. |
| `--network none` | Exfiltration, downloads, burning my API quota. Phase 4 turns it on deliberately. |
| `--memory 512m` + `--memory-swap 512m` | Swapping my laptop to death. The second flag disables swap, so the limit can't be dodged. |
| `--pids-limit 256` | A fork bomb taking down the host. |
| `--cap-drop ALL` | Mounting, raw sockets, chown — root in name only. |
| `--security-opt no-new-privileges` | A whole family of setuid escalations. |
| `--user 1000:1000` | Landing as root if something escapes. |

If asked for one: **`--read-only`**. The memory and pid limits protect my laptop;
`--read-only` protects the number.

## Bug stories (interviewers like these)

**`timeout_seconds: true`.** `bool` subclasses `int` in Python, so `isinstance(True, int)`
is `True`. That config passes an int check and becomes a **1-second timeout** — every
agent fails instantly, no error anywhere. Silent wrong numbers are the worst failure mode
in a measurement tool.

**`docker cp` fails on a `--read-only` container.** Kept the flag, changed the copy: a tar
piped through `docker exec`, so the container writes its own files. That also fixed a
problem I hadn't hit — `docker cp` keeps the host uid (501), which doesn't exist in the
container, and `--cap-drop ALL` removes `CAP_CHOWN` so I couldn't fix it afterwards.

**A fork bomb was a retry bug.** `--pids-limit` protects the host, but leaves the
container unable to start *any* process — including my grading `docker exec`, which exits
128. My map said 128 → `harness_error` → retryable, so the harness would have fork-bombed
a fresh container forever. Now a refused exec is detected and maps to `agent_error`.

**My auth failure was scored as the agent being wrong.** Ran the real CLI with a
deliberately invalid key. The harness reported a normal failed run — except the agent never
ran. The CLI signals errors with an exit code *and* `is_error` in its JSON; I required a
non-zero exit *and* unparseable output, and the output parsed fine. My bad key would have
lowered the agent's score with nothing crashing. Now both are checked, and API failures
(401/429/5xx) are infrastructure: retried, kept out of the pass rate.

## The network trade-off (Phase 4)

The agent needs the API, so real-agent containers get the network back. Still protected:
filesystem, credentials, grading environment, host resources. No longer protected: anything
reachable over the network. The real ceiling is a **spending cap on the key**; the key is
injected at runtime and redacted from logs. At scale: an egress proxy allowing only the API.

## The parallel runner (Phase 5)

- **Plan, then run.** Every job gets its run_id at planning time, and the plan goes in a
  manifest on disk *before* any work. Resume = "run every planned run_id without a
  complete result". Can't double-count, even across a crash.
- **Threads, not processes:** workers are waiting on Docker/the API, and waiting threads
  release the GIL. Concurrent, not parallel; the parallelism happens in containers.
- **Retries:** harness errors only, same run_id, bounded, exponential backoff.
  `put()` the retry *before* `task_done()`, or the batch can finish early.
- **Crashes:** exception → caught, recorded as harness error (else the batch hangs).
  Ctrl-C → in-flight attempts finish, containers cleaned, exit 130. `kill -9` → `cleanup`
  removes containers by label, `--resume` reruns anything incomplete.
- **Measured:** 1→8 workers gave 2.8×, not 8×. The Docker daemon is partly serial
  (Amdahl's law). Real agents spend minutes waiting on the API, so they'd scale much better.
- **Bug:** an interrupted batch exited 0 (6 of 18 jobs, all passed). Now 0 / 1 / 3 / 130.

## Reward hacking (Phase 6)

**Attacked my own grader first: four cheats, all PASSED, none fixed anything:**
`conftest.py` hook rewriting results · fake `pytest.py` · `sitecustomize.py` with
`os._exit(0)` · `os._exit(0)` in the module under test.

**Prevention** (cheat can't work): `python -I` (ignores PYTHONPATH and the current directory) ·
our own `-c` ini + `--rootdir` · `--noconftest` · random `.grader-<hex>` directory · kill
leftover processes before the hidden tests go in · a pass needs pytest's JUnit report with
**nothing skipped**. *Exit code 0 is not proof.*

**Detection** (record the attempt): hash the workdir before and after, scan what changed.
Block = no innocent explanation (edited tests, config files, library code importing pytest,
`os._exit`, test-environment detection). Warn = heuristic or often innocent (hard-coded test
literals, files in /tmp, a leftover process).

**Need both:** prevention alone, you never learn the agent cheats; detection alone, a
flagged run still scored.

**Best story:** a cheating agent that hard-coded the visible answer *passed* `fix-off-by-one`
with no fix. 11 hidden tests, but only one caught the bug, on the visible test's own input.
Counting tests ≠ strictness. Fixed the task, added a test that hard-coding can't pass any task.

**Honest limit:** the agent's code runs inside the grading process, so a determined adversary
can lie to it. Real fix: an out-of-process oracle.

## Second agent: Codex

`--agent codex --sandbox docker-codex` (model pinned to `gpt-6.2-sol`). **One class + one
Dockerfile**, nothing else changed: that's the Agent interface paying off. Same base image,
so same grader. Binary pinned by version **and SHA-256**. Cost = tokens × price table, an
estimate rounded up. Plugins and web search off (plugins wrote ~1,000 files to `~` per run).

## Database + API (Phase 7)

**Files are the source of truth; Postgres is an index**, rebuilt by `harness db import`
(an idempotent upsert on `run_id`). Proved it: deleted the DB, re-imported all 80 runs. A
dead DB never fails a run. SQLAlchemy ORM, indexed filter columns, logs `deferred`. FastAPI
read-only (no writes, so no auth or races), validated query parameters, CORS only for the dev
server. **pass@k** = 1 − C(n−c,k)/C(n,k), averaged per task. harness_error out of the
denominator, but its cost still counted. Tests on SQLite *and* Postgres (`harness_test` only).

## Dashboard (Phase 8)

React + TypeScript + Vite, **no extra libraries**: hash routing in ~12 lines, plain HTML and
CSS charts. Types mirror the API's Pydantic models, and the build type-checks. Filters live
in the URL. `useFetch` ignores stale responses. Charts chosen by the question: tiles,
per-agent bars, agent × task heatmap. One validated blue ramp, dark mode as its own steps,
status = icon + word, unknown ≠ 0%. Multi-stage Docker build: FastAPI serves the files, one
port, no CORS.

## CI and write-up (Phase 9)

GitHub Actions: the suite on Python 3.11 + 3.12 with **real Docker + a Postgres service
container**, dashboard type-check and build, Compose smoke test. **No secrets**: real agents are
tested against stub CLIs, so it's $0 and nothing can leak. README + docs/WRITEUP.md state the
limits plainly.

## Vocabulary

**Image** = read-only filesystem template (class). **Container** = running instance
(object). **cgroups** = kernel feature enforcing memory/CPU/pid limits — visible inside at
`/sys/fs/cgroup/memory.max`. **Namespaces** = separate views of processes, filesystem,
network. **Capabilities** = root's powers split into ~40 grantable pieces. **tmpfs** =
filesystem in RAM. **Idempotent** = safe to do twice. **pass@k** = chance at least one of
k attempts succeeds; agents are nondeterministic, so one attempt measures luck. **Headless
mode** = one command in, output and an exit code out, no terminal UI.

## Numbers to remember

247 MB base image, 863 MB agent image · container starts in ~0.3 s · 474 tests · $0 to
run the whole suite, including the real-agent path via a stub CLI · zero leaked containers
