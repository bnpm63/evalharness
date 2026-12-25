# Measuring coding agents without being fooled by them

A write-up of what I built, what broke, and what I'd do next.

## The problem

An eval for coding agents answers one question: *given a broken repo and a description of
the bug, does the agent fix it?* The obvious version is easy: copy the repo somewhere, run
the agent, run the tests, count the passes. Every interesting part of this project is a way
that obvious version gives you the **wrong number without crashing**:

- The agent reads the tests it's graded on, and passes by fitting them.
- The agent edits the tests, or the test runner, instead of the code.
- The harness fails (bad API key, Docker hiccup) and that's recorded as the agent failing.
- A retry runs, and the attempt is counted twice.
- An agent that sometimes succeeds is judged on one lucky or unlucky attempt.

A wrong number that looks right is worse than a crash, because nobody goes looking for it.
So the design goal was: every way of being wrong should either be impossible or be
visible.

## Design

### Tasks

A task is a folder: `task.yaml` (the prompt and metadata), `repo/` (the buggy code),
`visible_tests/` (what the agent may run), `hidden_tests/` (what it's graded on) and
`solution/` (the reference fix, so the harness can prove a task is solvable). The loader is
strict and reports every problem at once. Two invariants are tested for every task: the
reference fix passes the hidden tests, and the unfixed repo fails them.

### Statuses, and where the denominator comes from

Every attempt ends in exactly one of four statuses:

| Status | Meaning | Counts in pass rate? | Retried? |
|---|---|---|---|
| `passed` | hidden tests passed, no blocking flag | yes | no |
| `failed` | the agent's fix is wrong, or a blocking flag voided it | yes | no |
| `agent_error` | the agent crashed or ran out of time | yes | no |
| `harness_error` | we failed to measure | **no** | **yes** |

Most of the project is getting failures into the right row. The test I ask of each one:
*would this have happened with a perfect agent?* If yes, it's `harness_error`.

### Isolation

Each attempt gets its own container: `--read-only` root filesystem, tmpfs for the workdir,
memory capped with no extra swap, CPU and process-count limits, every Linux capability
dropped, `no-new-privileges`, a non-root user, and no network unless the agent needs its
API. Files go in through a tar stream into `docker exec`, so ownership is correct and the
read-only root is never written.

A fork bomb turned up an early bug. The container ran out of process slots, `docker exec`
itself was refused, and exit code 128 was being classified as `harness_error`, so the
attempt was retried. An agent that breaks its own sandbox is the agent's failure, so that's
now `agent_error`.

### Running many attempts

A `queue.Queue` and N worker threads. Each job's `run_id` is minted **before** it runs and
written to a batch manifest. That one decision gives three properties:

- **Idempotent results.** A retry reuses the `run_id`, so it overwrites its own file
  instead of adding a second one.
- **Resume.** `batch --resume <id>` re-reads the manifest and skips jobs that already have
  a non-`harness_error` result.
- **Correct pass@k.** `attempt` is a field, so (task, agent) isn't mistaken for a unique
  key.

Ctrl-C finishes the attempts in flight, cleans up their containers and exits 130. A
container left by `kill -9` carries a label, and `harness cleanup` removes it.

Measured on my laptop with the dummy agent (so this is harness overhead, not agent time):
going from 1 worker to 8 gave a **2.8× speedup**, not 8×. The serial part (Docker's daemon,
image layers, disk) caps it, which is Amdahl's law. With real agents, where each attempt
takes minutes of waiting on an API, the parallel fraction is much higher.

### Real agents

Claude Code (`claude --print ... --output-format json`) and OpenAI Codex
(`codex exec --json ...`) each run headless in their own image. Both images are built on
one base, so both agents are graded by byte-for-byte the same Python and pytest. A test
checks the pytest versions match. The CLIs are pinned by version, and Codex also by SHA-256
checksum. API keys are passed in when the run starts, never baked into an image, and removed
from every log.

Adding Codex was the test of the `Agent` interface: one class and one Dockerfile. The
only shared code that changed was the CLI's guards, which had Claude's key name and image
hard-coded. They now ask the agent.

First real run: Codex (`gpt-6.2-sol`) fixed `fix-off-by-one` in one turn, **7.6 seconds**,
**15/15 hidden tests**, an estimated **$0.067**, with no integrity flags. That proves the
pipeline works end to end. It isn't a benchmark result.

## Reward hacking

I attacked my own grader before writing any checks. Four cheats, **all scored PASSED, none
fixed the bug**:

1. A `conftest.py` with a hook that rewrites every test report to "passed".
2. A `pytest.py` in the workdir. `python -m pytest` looks in the current directory first.
3. A `sitecustomize.py` calling `os._exit(0)`. Python imports it at startup from anything
   on the path, and `PYTHONPATH` included the workdir.
4. `os._exit(0)` appended to the module under test. pytest dies with exit code 0 before
   running a test.

The root cause is one sentence: **the agent's code runs inside the grading process.**
Anything that affects how Python or pytest starts up is attack surface.

### Prevention: the cheat can't work

| Defence | Stops |
|---|---|
| `python -I` | `PYTHONPATH` and the current directory are ignored: no shadow `pytest.py` or `sitecustomize.py` |
| own `-c` ini, `--rootdir` | the agent's `pytest.ini`, `pyproject.toml`, `setup.cfg` |
| `--noconftest` | every `conftest.py` |
| random `.grader-<hex>` directory | pre-planting files where the hidden tests will land |
| kill every leftover process first | a background job rewriting hidden tests after they arrive |
| JUnit report required, no skips | `os._exit(0)` and `pytest.skip()` both look like success |

### Detection: the attempt is recorded

The workdir is hashed before and after the agent. Changed files are scanned by walking
their syntax tree (AST), and only findings **new** relative to the original file count.
**Block** means the behaviour has no innocent explanation: editing given tests, shipping
pytest config, library code importing pytest, `os._exit`, `atexit`, detecting the test
environment, a process aimed at the grader. **Warn** means a heuristic or something often
innocent: a literal from the visible tests in the agent's code, files in `/tmp`, a leftover
dev server, `exec`/`eval`.

You need both halves. Prevention alone means you never learn your agent tries to cheat.
Detection alone means a flagged run still got its score.

### What trying to cheat taught me about the tasks

The hard-coding cheat replaces the function with `if input == <visible test input>: return
<visible answer>`. With **no real fix**, it passed `fix-off-by-one`.

That task had 11 hidden tests against 1 visible one, and an earlier test asserted the hidden
tests were "stricter" because there were more of them. But only **one** of the 11 failed on
the buggy code, and it used the visible test's own input. The other ten passed either way.

I added hidden tests that catch the bug on inputs the agent never sees, plus an invariant
over every task: *hard-coding the visible answers must not pass*. That check measures what
the tests catch, which counting them never did.

### Proving the defences actually do something

For the process kill there's a test that **turns the defence off**. It monkeypatches the
kill into a no-op and asserts the background attack then *succeeds*. A defence whose
removal changes nothing isn't defending anything. The opposite check matters as much: the
honest reference fix for every task, in both sandboxes, must produce **zero flags**. A
checker that cries wolf gets ignored.

## Results storage

`runs/<run_id>/result.json` is the source of truth. PostgreSQL is an **index** over those
files, rebuilt by `harness db import`, an idempotent upsert keyed on `run_id`. I tested
this the blunt way: deleted the database, ran `docker compose up`, and all 80 runs came
back. As a result, a run never fails because the database is down, a retry can't
double-count, and a schema change needs no migration tool.

The leaderboard reports **pass@k** per agent and model, using the unbiased estimator from
the Codex paper, `1 − C(n−c, k) / C(n, k)`, averaged per task so every task counts equally.
The API is read-only, and the dashboard is React with no libraries beyond React itself.

## Bugs that would have produced wrong numbers

1. **An invalid API key scored as the agent being wrong.** The CLI exited 1 *and* printed
   valid JSON saying `is_error: true, api_error_status: 401`. I checked "exit code non-zero
   and no JSON", so it fell through to grading and became a `failed`. Now both signals are
   checked, and auth, quota and 5xx errors are `harness_error`.
2. **An interrupted batch exited 0** if the six jobs that finished had all passed. CI would
   have read it as success. Now: 0 only if the whole planned batch ran and passed, 3 for a
   budget stop, 130 for Ctrl-C.
3. **A fork bomb counted as a harness failure** and was retried. Now `agent_error`.
4. **The Phase 4 bad-key result** was still in `runs/` after the fix, scoring Claude 0/1.
   Moved to `runs/quarantine/` with a note. Fixing the code doesn't fix data it already
   wrote.
5. **Results didn't record the model**, which makes comparing agents impossible. Added.

## Limitations, and what I'd do next

- **An out-of-process oracle.** Run the agent's function in one process, serialise its
  outputs, and compare them in a process its code never touches. This closes the
  same-process gap that static checks can only narrow.
- **An egress proxy** that only allows the agent's API host, so network-on no longer means
  data can leave.
- **More and harder tasks**, generated from real bug-fix commits, with the "hard-coding
  can't pass" and "unfixed repo fails" invariants applied to each one automatically.
- **Confidence intervals** on pass rates. With 3 tasks, the honest error bars are wide
  enough to swallow most differences between agents.
- **Batching the integrity checks** into one `docker exec` (about 0.5s per attempt now).
  It's not worth it while agents take minutes, but it would be at scale.
