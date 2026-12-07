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

## Phase 1 — The task format and the loader

### What we built

A task is now just a folder on disk, with `task.yaml` for metadata, `repo/` for the broken
code, `visible_tests/` for a test the agent may run, `hidden_tests/` for the graded tests,
and `solution/` for the reference fix. We wrote three real tasks in that format and a
loader (`harness/tasks.py`) that turns a folder into a validated `Task` object or raises an
error listing everything wrong with it. 57 pytest tests cover it.

### The layout

```
tasks/fix-off-by-one/
    task.yaml            id, title, prompt, difficulty, timeout, tags
    repo/window.py       the broken code            -> agent sees this
    visible_tests/       1 failing test             -> agent sees this
    hidden_tests/        11 tests, the real grade   -> agent NEVER sees
    solution/window.py   the reference fix          -> agent NEVER sees
```

Only `repo/` and `visible_tests/` get copied into the sandbox while the agent works.
`hidden_tests/` is copied in after the agent has stopped. `solution/` is never copied in
during a real run — it exists so the DummyAgent can "cheat correctly" for free, and so we
can prove each task is solvable.

### How the code works, step by step

`load_task("tasks/fix-off-by-one")` in `harness/tasks.py`:

1. Check the path exists and is a folder. If not, stop immediately.
2. `_load_yaml()` reads `task.yaml` with `yaml.safe_load` and checks it parsed into a
   dict. Three ways to fail here, each with its own message: missing file, bad YAML
   syntax, valid YAML that isn't a mapping (e.g. a list).
3. Run one small checker per rule — `_check_keys`, `_check_schema_version`, `_check_id`,
   `_check_text`, `_check_difficulty`, `_check_timeout`, `_check_tags`, `_check_dirs`.
   Each one appends to a shared `problems` list and returns a usable value.
4. If `problems` is non-empty, raise `TaskValidationError` with **all** of them.
5. Otherwise build and return a frozen `Task` dataclass.

`load_all_tasks("tasks")` loops over the subfolders, skips anything starting with `.` or
`_`, calls `load_task` on each, and then checks no two tasks share an id.

### The rules the loader enforces, and why each exists

| Rule | Why |
| --- | --- |
| `schema_version` must equal 1 | When we change the format later, old tasks get a clear error instead of a mysterious `KeyError` |
| Unknown keys are rejected | `timout_seconds: 600` would otherwise be silently ignored and the task would run with the default timeout |
| `id` is lowercase, digits, single hyphens | ids become folder names, container names and database keys. Boring ids never need escaping |
| `id` must equal the folder name | Two names for one thing always drift apart |
| `timeout_seconds` is an `int > 0` and `<= 3600` | Stops a typo'd `timeout_seconds: 36000` from holding a worker hostage for 10 hours |
| `bool` is explicitly rejected for the timeout | In Python `isinstance(True, int)` is `True`, so `timeout_seconds: true` would quietly become 1 second |
| All four directories must exist and contain files | An empty `hidden_tests/` means pytest collects nothing and every agent "passes" |
| Every problem is reported at once | Fixing a task becomes one pass, not a guessing game |

### Key concepts

**Dataclass** — a Python class where you declare the fields and the decorator writes
`__init__`, `__repr__` and `__eq__` for you. `@dataclass(frozen=True)` makes instances
immutable: assigning to a field raises an error.

**Why `Task` is frozen** — a loaded task is a *fact about what is on disk*. If a later
stage could mutate it, two runs of the "same" task might not be the same task, and the
scores would not be comparable. Immutability turns that bug class into an exception.

**`yaml.safe_load` vs `yaml.load`** — plain `yaml.load` can construct arbitrary Python
objects from a file, which turns "read a config file" into "execute whatever the file
says". `safe_load` only builds dicts, lists, strings and numbers. Always `safe_load`.

**Fail fast / validate at the boundary** — check untrusted input once, at the edge of the
system, so everything downstream can assume it is well-formed. Here it buys real time: a
bad task fails in 2 milliseconds instead of 90 seconds into a container run.

**`tmp_path`** — a pytest fixture that hands each test its own fresh empty directory and
cleans it up afterwards. It is how we test "what if `task.yaml` is unparseable?" without
committing a broken task folder.

**Parametrized test** — `@pytest.mark.parametrize` runs the same test body over a list of
inputs, each reported as a separate test. `test_bad_timeouts` covers six bad timeout
values in one function, so a failure names exactly which value broke.

**Exit code** — the integer a process returns when it finishes. pytest uses 0 = all
passed, 1 = tests failed, 2 = collection or internal error, 4 = usage error, 5 = no tests
collected. This matters in Phase 2: "the code is wrong" and "the harness is broken" must
not be the same signal.

### Decisions and trade-offs

**A folder per task, not a Python file or a database row.**
Alternatives were defining tasks in Python (e.g. a `TASKS = [...]` list) or in Postgres. A
folder wins because it diffs cleanly in git, can be reviewed in a pull request, and someone
who doesn't write Python could add one. The cost is that the format is only as safe as the
loader — hence the validation.

**Added `visible_tests/`, which the original plan didn't have.**
Phase 6 wants to hash "the visible test files" and flag changes, but there were no visible
tests in the format. Two reasons to add them: an agent with no way to check its own work is
being tested unfairly, and the thing an agent would cheat by editing has to exist before we
can detect the edit. The visible test is deliberately weak (one case) so passing it is not
the same as being correct.

**Added `solution/` holding whole fixed files, not a `.patch`.**
A patch would need `git apply` inside the container and can fail to apply if the agent
touched nearby lines. Copying whole files over the repo is one `shutil.copy` and always
works. The cost is duplication: a change to `repo/window.py` means remembering to update
`solution/window.py`. The loader partly guards this by checking the solution's module names
are a subset of the repo's.

**Rejecting unknown keys instead of ignoring them.**
Strict is annoying when you want to scribble a note in the YAML, and great when you've
typo'd a field name. Silent misconfiguration is the worst failure mode in a measurement
tool, so strict wins. Adding a real new field is a one-line change to `OPTIONAL_KEYS`.

**Collecting all problems instead of raising on the first.**
More code (a `problems` list threaded through every checker) in exchange for one-pass
fixes. Worth it, and it's also why each checker returns `None` on failure rather than
raising — the caller keeps going and collects the rest.

**No baseline field in `task.yaml`.**
The first draft of the plan had each task declare "hidden tests fail before the fix, pass
after". But that is true of *every* valid task, so it is a universal rule, not per-task
configuration. It gets checked in Phase 2 with the real runner instead of trusted from a
config file. For now I checked it by hand, and all three tasks behave: broken code exits
non-zero, `solution/` exits 0.

**One thing I found while checking that:** `add-word-frequencies` exits with **2**, not 1,
because the missing function makes the test file fail to import — a collection error, not a
test failure. So Phase 2's grader cannot simply treat exit code 2 as "harness broke". The
rule will be: 0 = pass, 1 and 2 = the agent's fault, 3/4/5 = our fault.

### Likely interview questions

**Q: Why are the graded tests hidden from the agent?**
If the agent can read them it can satisfy them without fixing the bug — special-casing the
exact inputs the test uses. If it can write them it can make them pass trivially. Hiding
them means the only reliable way to score is to actually fix the code. It also means the
visible test can be weak on purpose, so I can see the gap between "passes the test it was
given" and "is actually correct".

**Q: Why validate `task.yaml` at all? You wrote the tasks yourself.**
Because the cost of a bad task is a wrong number I might not notice. If `hidden_tests/` is
empty, pytest collects nothing, exits 0, and every agent scores 100% on that task — my
benchmark now lies and nothing crashed. Validation is cheap and it runs in CI, so a typo in
a committed task fails the build instead of inflating a result.

**Q: Why is `Task` immutable?**
A task is a fact about what's on disk at load time. If anything downstream could mutate it
— change a timeout, rewrite a prompt — two runs labelled with the same task id might not
have been the same task, and comparing their scores would be meaningless. Freezing the
dataclass makes that mistake an exception instead of a silent data-quality bug.

**Q: What happens if two tasks have the same id?**
`load_all_tasks` raises. Ids are the key I group results by, so duplicates would merge two
different tasks' results into one pass rate. I check for it explicitly rather than relying
on folder names being unique, because the id and the folder name are separate fields — the
loader also enforces that they match, which is the other half of the same protection.

**Q: Why collect every validation error instead of failing on the first?**
Fixing a task becomes a single pass instead of a loop of run-fix-run. It costs a little
structure: each checker appends to a shared list and returns `None` on failure instead of
raising, and `load_task` raises once at the end. The only place I deliberately stop early
is an unreadable `task.yaml` — with no metadata there is nothing further to check.

### Explain it yourself

1. Walk through what happens, function by function, when `load_task` is given a folder
   whose `task.yaml` is missing `prompt` and whose `hidden_tests/` is empty. How many
   errors come back, and in what form?
2. Someone proposes dropping `visible_tests/` to make the benchmark harder. Give the
   argument for keeping it, and say what Phase 6 would lose without it.

---

## Phase 2 — Runner v0, the Agent interface, and the CLI

### What we built

The harness now actually runs something. `harness/runner.py` copies a task into a
throwaway directory, hands it to an agent, copies the hidden tests in *after* the agent
stops, runs pytest, and writes the outcome to `runs/<run_id>/result.json`. There is an
`Agent` interface with two dummy implementations and a stub for the real one, and a Typer
CLI. 139 tests, all free, all in about 8 seconds.

No Docker yet. The agent runs as me, on my laptop, with access to my files — which is
fine for DummyAgent because I wrote it, and is exactly why the real agent does not arrive
until after Phase 3.

### Try it

```bash
.venv/bin/python -m harness list
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent dummy        # FAIL, exit 1
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent dummy-solve  # PASS, exit 0
.venv/bin/python -m pytest
```

### The five steps, in order

The order of operations *is* the integrity of the benchmark:

| # | Step | What happens |
| --- | --- | --- |
| 1 | **stage** | `repo/` files to the top of a temp dir, `visible_tests/` into a subfolder |
| 2 | **verify** | assert no hidden test is in there, and the staged repo is not already fixed |
| 3 | **agent** | `agent.run(workdir, prompt, timeout)` — it may edit anything in the workdir |
| 4 | **grade** | *now* copy `hidden_tests/` in, run pytest, read the exit code |
| 5 | **record** | write `runs/<run_id>/`, then delete the temp dir in a `finally:` block |

Step 2 looks redundant and isn't. It is an assertion about the one thing every number in
this project depends on, it costs microseconds, and it has tests — so a future refactor
that copies the task folder wholesale fails loudly instead of quietly handing every agent
the answer key.

### The files

```
harness/results.py   RunResult, the four statuses, the pytest exit-code map
harness/agents.py    Agent interface, DummyAgent (noop + solve), ClaudeCodeAgent stub
harness/runner.py    stage_workdir, the two assertions, grade, run_attempt
harness/cli.py       typer app: `run` and `list`
harness/__main__.py  makes `python -m harness` work
```

### Four statuses, not two

This is the single most important design decision in the phase.

```python
PASSED        # every hidden test passed
FAILED        # the agent was wrong (tests failed, or its code won't even import)
AGENT_ERROR   # the agent itself crashed or ran out of time
HARNESS_ERROR # our fault: broken task, pytest misused, copy failed
```

A boolean pass/fail would collapse "the agent was wrong" and "my harness broke" into the
same number, and my pass rate would silently absorb my own bugs. With four statuses,
Phase 5 can retry `HARNESS_ERROR` and *only* that. **Retrying a wrong answer until it
passes is me reward-hacking my own benchmark** — that sentence is the whole reason the
enum exists.

### pytest exit codes, and the trap in them

| Code | Meaning | Our status |
| --- | --- | --- |
| 0 | all passed | `PASSED` |
| 1 | tests failed | `FAILED` |
| 2 | interrupted, incl. **collection errors** | `FAILED` |
| 3 | pytest internal error | `HARNESS_ERROR` |
| 4 | we invoked pytest wrongly | `HARNESS_ERROR` |
| 5 | **no tests collected** | `HARNESS_ERROR` |

Two of these are the interesting ones.

**Code 2** is the trap I found in Phase 1. `add-word-frequencies` asks the agent to write
a function that doesn't exist yet, so if it doesn't write it, the test file fails to
*import* — a collection error, exit 2, not a test failure. "Exit 2 means pytest broke"
would have classified a perfectly ordinary agent failure as my infrastructure breaking,
and Phase 5 would have retried it forever. So 2 maps to `FAILED`.

**Code 5** is the empty-`hidden_tests/` disaster from quiz question 3. If a grader reads
"no tests failed" as success, every agent scores 100%. Mapping 5 to `HARNESS_ERROR` means
a task with no tests in it crashes loudly instead of inflating every result.

The pass/fail decision comes from the exit code, which is a documented contract. The test
*counts* come from parsing pytest's summary line — those are for the dashboard only. If I
ever decided pass/fail by parsing text, the benchmark would break the day pytest reworded
its output.

### The Agent interface

```python
class Agent(ABC):
    name = "agent"

    @abstractmethod
    def run(self, workdir: Path, prompt: str, timeout_seconds: int) -> AgentResult: ...
```

Three things are deliberately missing, and each absence is a decision:

- **No task object.** An agent gets a directory and a string. It cannot reach
  `hidden_tests/` or `solution/` even by accident, because it is never handed anything
  that knows where they are. Security by not-having-the-reference, which is stronger than
  security by remembering-not-to-look.
- **No `passed` field on `AgentResult`.** An agent reports *what it did*; the grader
  decides whether it worked. Keeping those apart is what stops an agent from being able
  to claim success.
- **No exceptions for ordinary trouble.** `run` returns `AgentResult(ok=False, error=...)`
  instead. One misbehaving agent must not take down a worker that is managing other
  attempts — and `run_attempt` wraps the call in `try/except Exception` anyway, as a belt
  as well as braces.

### Why DummyAgent carries the whole test suite

`DummyAgent` has two modes:

- **`noop`** changes nothing. If this mode ever scores a pass, the task or the grader is
  broken.
- **`solve`** copies `solution/` over the repo. If this mode ever fails, the task is not
  solvable by its own reference fix.

Together they are a two-sided check on the harness, and they are free and instant and
deterministic. That is why 139 tests run in 8 seconds and cost $0. Testing a harness by
calling a real LLM would be slow, expensive, and nondeterministic — so the tests would be
worthless as a regression signal, which is the only thing tests are for.

`solve` needs the reference fix, which the interface won't give it, so it is passed in at
construction time by `build_agent(spec, task=...)` — the caller already knows the task.
The agent still only ever writes inside its workdir, and there's a test for that.

### Key concepts

**ABC / abstract base class** — a class you cannot instantiate, which declares methods
subclasses must implement (`@abstractmethod`). `Agent()` raises `TypeError`. It turns "you
forgot to write `run`" from a confusing runtime crash into an immediate, obvious error.

**Interface / polymorphism, concretely** — `run_attempt` calls `agent.run(...)` without
knowing or caring which class it got. Adding a competitor agent is a new class in
`agents.py`; the runner, grader, database and dashboard don't change. That's the payoff.

**Idempotent, concretely** — `run_id` is a UUID minted *before* the work starts, and the
result is written to `runs/<run_id>/result.json`. Writing it twice overwrites the same
file. If results were appended to one log, a retry would add a second row and the pass
rate would count one attempt twice. There's a test (`test_writing_twice_overwrites...`)
that pins this.

**Why `attempt` is a field** — real agents are nondeterministic. `(task, agent)` is not a
unique key; `(task, agent, attempt)` is. Without this, one attempt per task reports luck
as capability, and you can never compute pass@k.

**`subprocess.run`** — starts a child process and waits for it. We use `capture_output=True`
to collect stdout/stderr, `text=True` to get strings instead of bytes, `cwd=` to set the
working directory, `env=` to control environment variables, and `timeout=` to kill it if
it hangs (raising `TimeoutExpired`). Grading runs in a subprocess rather than in-process
so a hanging or crashing test can't take the harness with it.

**`sys.executable`** — the path to the Python currently running. Using it instead of
`"python"` guarantees the grader uses the same interpreter and virtualenv as the harness,
not whatever `python` happens to mean on the `PATH`.

**`try/finally` for cleanup** — the temp directory is deleted in a `finally:` block, so it
goes away whether the run passed, failed, raised, or was interrupted. Tested both ways. In
Phase 3 the same pattern applies to destroying containers, where leaking them actually
costs memory.

**`tempfile.mkdtemp`** — creates a fresh uniquely-named directory. Each attempt gets its
own, which matters more than it sounds: if attempt 2 reused attempt 1's directory it would
inherit attempt 1's fix and score a free pass. There's a test for that too.

**PYTHONPATH** — an environment variable listing extra directories Python searches for
imports. We set it to the workdir so `from calc import add` works from inside
`hidden_tests/`.

**Typer** — builds a CLI from a function's type hints, so options are declared once
instead of twice (argparse makes you declare each option for the parser *and* for the
function). `typer.testing.CliRunner` invokes the app in-process, so CLI tests are as fast
as any other test.

### Decisions and trade-offs

**A flat workdir, and PYTHONPATH instead of a `conftest.py`.**
The repo's modules sit at the top of the workdir and the tests sit in subfolders, so the
tests need the workdir on `sys.path`. The obvious fix is a `conftest.py` at the root,
which pytest would pick up automatically. I used the `PYTHONPATH` environment variable
instead, because **a `conftest.py` is a file the agent could edit to change how its own
grading runs** — it could add fixtures, skip tests, or monkeypatch its own code. An
environment variable set from outside the workdir is not reachable from inside it.

**Grading in a subprocess, with its own timeout.**
Running pytest in-process would be faster and simpler. But I'd be importing code an agent
wrote into my own interpreter: an infinite loop wedges the harness, a `sys.exit()` kills
it, a `monkeypatch` of `assert` poisons every later run. A subprocess costs ~150ms and
gives me a kill switch and a clean interpreter.

**A hanging fix is `FAILED`, not `HARNESS_ERROR`.**
When grading times out it's because the agent's code doesn't terminate. That's wrong code,
not broken infrastructure, so it must not be retried. The judgement call: `AGENT_ERROR`
would also be defensible, but I reserved that for the *agent process* breaking rather than
the agent's *output* being bad.

**The two assertions are separate functions, because of a bug I hit.**
My first version checked for leaked files by filename across both `hidden_tests/` and
`solution/`. It immediately flagged `window.py` on every single run — because
`solution/window.py` is *supposed* to share its name with `repo/window.py`. The check was
wrong, not the staging. So:

- `assert_hidden_tests_absent` matches by **filename** (hidden test names like
  `test_window_hidden.py` are distinctive, and a leak anywhere in the tree is a leak).
- `assert_repo_is_not_already_solved` compares **content** — before the agent runs, no
  staged file should be byte-identical to its reference fix.

The second check turned out to be more valuable than the one I set out to write. It
catches two separate disasters: the solution leaking in, *and* a task whose `repo/` and
`solution/` are identical, meaning the task has no bug and every agent gets a free pass.

**Results to JSON first, database later.**
Phase 7 adds Postgres. Writing JSON now means the database is a *second* place results go,
not a dependency, so the harness keeps working with Postgres down and I can run tasks
before the DB exists. The cost is two write paths to keep in sync later.

**Logs in separate files, not inside the JSON.**
An agent transcript can be hundreds of kilobytes. `result.json` holds
`"agent_log_path": "agent.log"` instead, so the result file stays readable in a terminal.

**Exit code 1 for "didn't pass", 2 for "couldn't start".**
`run` exits 1 when a run fails and 2 when the task is invalid. CI can tell the difference
between a failing benchmark and a broken benchmark without parsing output.

### Likely interview questions

**Q: Walk me through one run.**
`load_task` validates the folder. `stage_workdir` copies `repo/` to the top of a fresh
temp dir and `visible_tests/` into a subfolder. Two assertions fire: no hidden test in the
tree, and no staged file byte-identical to the reference fix. Then `agent.run(workdir,
prompt, timeout)` — the agent edits whatever it wants. When it returns, *then*
`hidden_tests/` is copied in and pytest runs in a subprocess with `PYTHONPATH` set to the
workdir. Its exit code maps to one of four statuses, the result is written to
`runs/<run_id>/`, and a `finally:` block deletes the temp dir.

**Q: Why four statuses instead of a boolean?**
Because "the agent was wrong" and "my harness broke" need different handling. Phase 5
retries infrastructure failures, and if a wrong answer were retryable I'd eventually
retry my way to a pass — which is reward hacking my own benchmark. A boolean would also
let my own bugs quietly lower every agent's score, and I'd have no way to notice.

**Q: How do you know the agent can't see the hidden tests?**
There's a `SpyAgent` in the test suite whose `run` records every file it could reach, and
a test asserting that list is exactly `["calc.py", "visible_tests/test_calc.py"]`. I check
it from the agent's point of view rather than from the runner's, because that's the claim
that matters. On top of that, the agent interface never receives the task object, so it
has no way to learn where the hidden tests live.

**Q: Why run pytest in a subprocess instead of importing it?**
I'm executing code an agent wrote. In-process, an infinite loop hangs my harness, a
`sys.exit()` kills it, and anything it monkeypatches leaks into later runs. A subprocess
gives me a timeout I can enforce, a clean interpreter each time, and an exit code that's a
documented contract. It costs about 150 milliseconds.

**Q: What makes writing a result idempotent, and why do you care?**
The `run_id` is a UUID created when the job is made, before any work happens, and the
result is written to a directory named after it. Writing twice overwrites. I care because
Phase 5 retries infrastructure failures: if results were appended somewhere, a retried
attempt would appear twice and the pass rate would be computed over a denominator that
doesn't match reality.

**Q: You said there's no isolation in this phase. Isn't that dangerous?**
It is, which is why only `DummyAgent` runs here — code I wrote, which does nothing or
copies three files. The real agent executes arbitrary shell commands, so it doesn't get to
run until Phase 3 puts a container around it. Building the runner first and the sandbox
second meant I could get the ordering and the grading right without also debugging Docker.

### Explain it yourself

1. Someone moves the hidden-test copy from step 4 to step 1 "to simplify the code". What
   exactly breaks, and what would the dashboard show you?
2. Why is a `conftest.py` at the root of the workdir a worse choice than setting
   `PYTHONPATH`? Answer it as a security argument, not a style one.

---

## Phase sections still to come

_(Added as we complete each phase: What we built · How it works · Key concepts ·
Decisions and trade-offs · Likely interview questions · Explain it yourself.)_
