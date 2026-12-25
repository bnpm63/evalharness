# KNOWLEDGE.md — Coding Agent Eval Harness

My study guide. One section per phase, plus a pitch and glossary at the top.

---

## 60-second pitch

I built an evaluation harness that measures how well AI coding agents actually fix bugs, and
most of the work went into making sure the number it reports can't be wrong without anyone
noticing.

Each **task** is a small Python repo with a real bug, a prompt, visible tests the agent can
run, and **hidden tests** it never sees. Every attempt runs in its own locked-down Docker
container: read-only filesystem, memory, CPU and process limits, no Linux capabilities, a
non-root user, and no network unless the agent needs its API. The agent can be Claude Code
or OpenAI Codex running headless, a free dummy agent, or one of 12 deliberately cheating
agents. Adding Codex took one class and one Dockerfile, and nothing else changed. When the
agent stops, I kill everything it left running, copy the hidden tests into a randomly named
directory, and run pytest in a hardened mode.

The part I'm proudest of is **reward hacking**. I attacked my own grader first: four cheats
passed it without fixing anything, including a `sitecustomize.py` that exits with code 0
before pytest runs a test. I fixed the grader so those can't work, then added detection that
compares the workdir before and after and flags edited tests, config files and the like. A
blocking flag voids a pass. Trying to cheat also showed one of my tasks could be passed by
hard-coding the visible answer, because only one of its 11 hidden tests actually caught
the bug.

A job queue and worker pool run attempts in parallel. Only infrastructure failures are
retried, run IDs make every write idempotent, and an interrupted batch resumes. Results are
JSON files on disk, indexed in **Postgres** with SQLAlchemy, served by a read-only **FastAPI**
API, and shown in a **React + TypeScript** dashboard with **pass@k** per agent and task. CI
runs all 470-plus tests with real Docker and Postgres, for $0.

What I learned: measuring an agent is mostly a systems problem, not an AI problem. The hard
parts were isolation, cleanup, idempotency, and not fooling myself.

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

> **Corrected in Phase 6:** "the hidden tests are stricter because there are more of them" was
> wrong. `fix-off-by-one` had 11 hidden tests but only one caught the bug, on the visible
> test's own input, so hard-coding that answer passed. What matters is that hidden tests catch
> the bug on inputs the agent never saw. There's now a test for exactly that.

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

## Phase 3 — The Docker sandbox

### What we built

Every attempt now runs inside a throwaway container with limits on memory, CPU and
processes, no network, a read-only root filesystem, no Linux capabilities and a non-root
user. The container is destroyed in a `finally` block whatever happens.

The design move that made it work: the execution environment became an **interface** with
two implementations. `LocalSandbox` is a temp directory and a subprocess — fast, free,
no isolation. `DockerSandbox` is a container. The runner, the grader and the agents are
identical in both, so the fast path and the safe path cannot drift apart, and CI can test
everything except Docker itself without needing Docker.

178 tests. 29 seconds with Docker, 8 without.

### Try it

```bash
.venv/bin/python -m harness build-image
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent dummy-solve --sandbox docker
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent claude-code   # refused
```

### Images vs containers

An **image** is a read-only, layered filesystem template plus defaults — ours has Python
3.11 and pytest 8.4.2 already installed. A **container** is a running instance of an image
with its own process list, filesystem view and network namespace. Image is to container
roughly as class is to object.

The practical consequence is where the time goes. Building the image took 11 seconds and
247 MB, **once**. Starting a container from it takes about a third of a second. That ratio
is what makes one-container-per-attempt affordable. If each attempt ran `pip install
pytest`, every attempt would pay ~10 seconds and need a working network — and the
benchmark would silently depend on PyPI being up.

The image also pins `pytest==8.4.2`. An unpinned install means a run in March and a run in
June could be graded by different test runners, so the scores wouldn't be comparable. A
benchmark whose environment drifts isn't measuring the agent any more.

### Why sandbox at all

The agent runs arbitrary shell commands — that is its *job*, not a risk we might avoid.
`rm -rf ~`, `curl something | sh`, `cat ~/.ssh/id_rsa`, a fork bomb, an infinite loop. It
doesn't need to be malicious; an LLM that decides `rm -rf` is the fastest way to a clean
checkout does the same damage as one that meant it.

So the only safe assumption is: **everything the agent can reach is disposable, and
everything outside is unreachable.**

### Every `docker` flag, and what it stops

```
--network none                    no network namespace at all
--memory 512m --memory-swap 512m  hard memory ceiling, swap disabled
--cpus 1.0                        one core's worth of CPU time
--pids-limit 256                  maximum number of processes
--cap-drop ALL                    remove every Linux capability
--security-opt no-new-privileges  setuid binaries cannot escalate
--read-only                       the image's filesystem cannot be written
--tmpfs /work:size=128m,mode=0777 writable work area, in RAM
--tmpfs /tmp:size=64m,mode=1777   writable temp, in RAM
--user 1000:1000                  run as `agent`, never root
--workdir /work                   commands start where the task is
```

| Flag | What goes wrong without it |
| --- | --- |
| `--network none` | The agent can exfiltrate the task, download tools, or hit my API quota. Phase 4 has to turn this on to reach the API, and making that an *explicit* change rather than a default is the whole point of starting here. |
| `--memory` | An agent that allocates without bound swaps my laptop to death. With it, the container gets OOM-killed and the host doesn't notice. |
| `--memory-swap` equal to `--memory` | Without this, the container dodges the memory limit by paging to disk. Equal values disable swap entirely. |
| `--cpus` | One attempt starves the other workers in Phase 5. |
| `--pids-limit` | `while :; do :& done` takes the host down. |
| `--cap-drop ALL` | Even root inside a container has capabilities by default — mounting filesystems, raw sockets, changing ownership. Dropping all of them removes most known escape routes. |
| `--security-opt no-new-privileges` | Closes a whole family of setuid escalations in one flag. |
| `--read-only` | **The agent could patch pytest.** It is graded by pytest, so if it can edit pytest's own source it can make every test pass. This flag is the one I'd point at in an interview. |
| `--user 1000:1000` | Defence in depth. If something does escape, it lands as an unprivileged user. |

### Two things I got wrong, and what they taught me

**1. `docker cp` does not work on a read-only container.**

My first `put_dir` used `docker cp`. The daemon refused: `container rootfs is marked
read-only`. `--read-only` blocks the *daemon* from writing into the container at all, even
into a tmpfs mount that is itself writable.

Two ways out: drop `--read-only`, or change the copy. I kept the flag, because being
unable to patch pytest is worth more than a convenient copy, and piped a tar through
`docker exec -i … tar -x` instead. The container's own process does the writing, which the
tmpfs allows.

That turned out to fix a second problem I hadn't hit yet. `docker cp` preserves the host's
numeric uid — 501 on my Mac — which doesn't exist in the container. The agent would have
owned none of its own files and couldn't have edited them. And I couldn't fix it with
`chown` afterwards, because `--cap-drop ALL` removes `CAP_CHOWN`. Extracting via
`docker exec` runs as uid 1000, so the files come out owned by `agent` for free.

**2. A fork bomb leaves the container unusable — and that was a retry bug.**

I wrote a test asserting that after a fork bomb the container still works, because
`--pids-limit` should contain it. It doesn't work that way. The limit protects the *host*
perfectly, but the container is left with no spare process slots, so even the harness
can't `docker exec` into it any more — starting a process needs a process. The error:

```
OCI runtime exec failed: ... unable to spawn stage-1: Resource temporarily unavailable
```

That exits **128**, and my exit-code map said 128 → `HARNESS_ERROR` → **retryable**. So a
fork-bombing agent would have been retried forever, fork-bombing a fresh container every
time.

The fix: `ExecResult.sandbox_broken`, set when Docker reports it couldn't start the command
at all (exit 126/127/128 *plus* a runtime error message — the exit code alone can't tell
"Docker refused" from "our command exited 128"). `grade()` maps that to `AGENT_ERROR`: the
agent wrecked its own sandbox, which is its own failure and must never be retried. There
are now two tests — one that the detector fires on a real fork bomb, and one that it does
*not* fire when our own command simply exits 128.

### The Sandbox interface

```python
class Sandbox(ABC):
    def put_dir(self, host_dir, dest_rel=".")   # copy a directory in
    def list_files(self)                        # what is in here, relative paths
    def read_bytes(self, rel_path)              # read one file out
    def exec(self, argv, timeout_seconds, env)  # run a command, wait, return ExecResult
    def close(self)                             # destroy it; safe to call twice
    python_argv                                 # [sys.executable] vs ["python"]
```

Used as a context manager, so teardown is in a `finally` I can't forget:

```python
with build_sandbox("docker") as box:
    box.put_dir(task.repo_dir)
    box.exec(["python", "-m", "pytest", "hidden_tests"], timeout_seconds=120)
```

`Agent.run` changed from taking a `workdir` to taking a `sandbox`. That's the important
part of the refactor: a real agent needs to *run commands*, and those commands must
execute inside the container. Handing it a sandbox rather than a path means it has no way
to run anything anywhere else.

### Key concepts

**tmpfs** — a filesystem that lives in RAM. `--tmpfs /work:size=128m` gives a writable
work area that is size-capped and vanishes with the container, so an agent can't fill the
disk and nothing survives to contaminate the next attempt.

**Linux capabilities** — root's powers, split into ~40 separately grantable pieces
(`CAP_NET_RAW`, `CAP_CHOWN`, `CAP_SYS_ADMIN`…). Containers get a reduced set by default;
`--cap-drop ALL` takes the rest, so root inside the container is root in name only.

**cgroups (control groups)** — the kernel feature that enforces `--memory`, `--cpus` and
`--pids-limit`. You can see the result from inside: `/sys/fs/cgroup/memory.max` reads
`536870912` in our container, and there's a test asserting exactly that.

**Namespaces** — the kernel feature behind isolation: separate views of the process table,
the filesystem, the network, hostnames. `--network none` means "no network namespace
content at all", which is why `/sys/class/net` has no `eth0` inside.

**OOM killer** — when a cgroup hits its memory limit, the kernel kills a process in it.
That's why `test_a_memory_hog_is_killed_not_the_host` asserts a non-zero exit rather than
a specific error: killed-by-kernel or refused-by-allocator are both fine, and neither
touches my laptop.

**Defence in depth** — stacking independent protections so one failure isn't total. Here:
non-root *and* no capabilities *and* read-only *and* no network. Any one could have a hole.

**`finally` for teardown, concretely** — with the local sandbox a leak costs a temp
directory. With Docker it costs a container holding 512 MB until someone notices. `rm
--force` rather than a polite `stop`, because the container may still be running the
agent's infinite loop. After 178 tests: `docker ps -a --filter name=harness-` returns zero
rows, and two tests pin that.

**Skipping vs failing in CI** — the Docker tests use `pytest.mark.skipif(not
docker_available())`, so the suite passes on a machine without Docker instead of failing
confusingly. That matters for Phase 9's CI, where the only agent is DummyAgent.

### Decisions and trade-offs

**An interface with two implementations, rather than Docker everywhere.**
The honest alternative was "always use Docker, delete the local path". It's simpler and
removes the risk of the two drifting. I kept both because the test suite runs DummyAgent
hundreds of times, and ~0.3s of container startup each would turn an 8-second suite into
minutes — and a slow suite is a suite you stop running. The drift risk is handled by a
`sandbox_kind` fixture that runs the behavioural tests in *both* environments.

**`trusted` on the Agent class, and a CLI guard.**
`DummyAgent.trusted = True`, `ClaudeCodeAgent.trusted = False`, and the base class
defaults to `False` so anything new is untrusted until someone says otherwise. The CLI
refuses to run an untrusted agent in the local sandbox. Without this, forgetting
`--sandbox docker` silently hands an LLM my home directory. I'd rather have the guard than
rely on remembering a flag.

**Container per attempt, not a reused container.**
Reusing one container would save ~0.3s per attempt. It would also let attempt 1's
leftovers — installed packages, modified files, background processes — change attempt 2's
result, and nondeterminism in a measurement tool is worse than slowness.

**A long-lived container with `sleep infinity`, driven by `docker exec`.**
The alternative is `docker run <command>` per step, but the steps have to share a
filesystem in a specific order: stage, agent, *then* hidden tests. One container I exec
into keeps that ordering explicit and in one place.

**Timeouts enforced on the host side.**
`exec` puts the timeout on the `docker exec` process, so the harness never waits forever.
The command inside may still be running afterwards — which is exactly why `close()` uses
`rm --force`.

**The image is built on demand, cached.**
`ensure_image()` runs before every Docker run. `docker image inspect` is a local metadata
lookup, so the common case is milliseconds, and there's a test asserting the cached call
takes under 5 seconds. Building per attempt would add ~11s and a network dependency to
every attempt.

### Likely interview questions

**Q: Explain images versus containers.**
An image is a read-only layered filesystem template plus defaults — mine has Python 3.11
and a pinned pytest. A container is a running instance of one, with its own process table,
filesystem view and network namespace. Class and object is the right analogy. The reason
it matters for me is cost: the image took 11 seconds to build once, a container starts in
about a third of a second, and that's what makes a fresh sandbox per attempt affordable
instead of reusing one and getting contaminated results.

**Q: Why does the agent need a sandbox? Isn't it just writing Python?**
It's running shell commands it chooses itself — that's the capability I'm measuring. It
can `rm -rf`, read my SSH keys, install packages, loop forever, or fork until the machine
dies. None of that requires malice; an agent that decides deleting the repo is the fastest
path to a clean state does the same damage as one that meant it. So I assume everything
inside is disposable and everything outside is unreachable.

**Q: Which flag matters most, and why?**
`--read-only`. The agent is graded by pytest, so if it can write to pytest's own source it
can make every test pass without fixing anything — the measurement destroys itself. The
memory and pid limits protect my laptop, which matters, but `--read-only` protects the
*result*, which is the thing the project exists to produce.

**Q: You dropped all capabilities and run as non-root. Isn't one of those enough?**
Probably, most days. Defence in depth: container escapes are usually a chain, and each
independent layer breaks a different link. The concrete payoff was accidental — dropping
`CAP_CHOWN` is what forced me to get file ownership right at copy time instead of patching
it afterwards, and the copy-time version is the better design.

**Q: What happens if the harness crashes mid-run?**
`close()` is in a `finally` block, so the container is force-removed on every path:
success, failure, exception, or a container still running an infinite loop. I use `rm
--force` rather than a graceful stop for exactly that last case. A leaked container holds
its 512 MB until someone notices, which in Phase 5 with eight workers means gigabytes. I
have two tests on it, and after a full 178-test run `docker ps -a --filter name=harness-`
is empty.

**Q: A fork bomb — walk me through what the harness does.**
`--pids-limit 256` stops it; the host is unaffected. But the container is left with no
free process slots, so my own `docker exec` for grading can't start either — it fails with
exit 128 and an OCI runtime error. I originally mapped 128 to `harness_error`, which is
the retryable status, so the harness would have fork-bombed a fresh container forever. Now
`ExecResult.sandbox_broken` detects "Docker couldn't start the command" by matching the
runtime message as well as the exit code, and that maps to `agent_error` — the agent
wrecked its own sandbox, so it's a real failure and never retried.

**Q: Why keep an unsandboxed execution path at all? Isn't that a liability?**
Speed, and I bounded the liability. The harness's own suite runs DummyAgent hundreds of
times; container startup would make it minutes instead of seconds, and I'd stop running
it. The bound is the `trusted` flag — only agents whose code I wrote may run locally, and
the CLI refuses the rest with a non-zero exit. The two paths are kept honest by a fixture
that runs the behavioural tests in both.

### Explain it yourself

1. Someone suggests `--network none` is paranoid because the tasks are offline anyway.
   Phase 4 is about to need the network. Make the argument for starting with it off, in
   terms of what you'd be able to say about a result later.
2. Walk through `put_dir` and explain, without looking, why it builds a tar and pipes it
   through `docker exec` instead of calling `docker cp`. There are two separate reasons.

---

## Phase 4 — The real agent: Claude Code, headless, in the container

### What we built

`ClaudeCodeAgent` runs Claude Code in headless mode inside a second Docker image that layers
the CLI on top of the base sandbox. It passes the API key in at `docker exec` time, parses
the CLI's JSON result for cost and turn count, redacts the key out of every log, and sorts
failures into "the agent couldn't do it" versus "my infrastructure broke". The container's
network is switched on for this agent only, announced every time.

The whole path is tested for $0 by pointing the agent at a **stub `claude` script** that
prints whatever JSON a test wants. 230 tests. The one paid run is yours to do (see below).

### Try it

```bash
cp .env.example .env            # then paste your key in; .env is gitignored
.venv/bin/python -m harness build-image --image harness-sandbox-agent:0.1
.venv/bin/python -m harness run --task tasks/fix-off-by-one \
    --agent claude-code --sandbox docker-agent --max-cost 0.50
```

### Headless mode, concretely

```
claude --print "<prompt>" --output-format json --dangerously-skip-permissions
```

| Flag | Why |
| --- | --- |
| `--print` | Headless: one command in, output and an exit code out, no terminal UI. |
| `--output-format json` | One JSON object at the end with `total_cost_usd`, `num_turns`, `is_error` and the result. Parsing that beats scraping a human-readable transcript. |
| `--dangerously-skip-permissions` | Normally Claude Code asks before each command. Headless, nobody's there to answer, so the run stalls and scores zero for reasons unrelated to ability. **It's acceptable only because of Phase 3** — the container is what makes this safe, not the flag. |

### The security trade-off (the interview question for this phase)

Phase 3 ran with `--network none`. This agent can't: it has to reach the API. So the network
goes back on, and that is a **real weakening**, not a formality.

**What the container still protects** with network on: my laptop's filesystem, my SSH keys,
my shell, the grading environment (`--read-only`), and the host's memory and CPU.

**What it no longer protects:** anything reachable over the network. The agent could reach
any host, send the task's contents anywhere, or be talked into something by text it reads
in the repo (prompt injection) and then act on it with a working connection. And my API
key's balance.

**What I did about it, and why it's enough at this scale:**

- **A dedicated key with a low spending cap** set in the console. The worst case is bounded
  by money I chose to risk, not by my code being correct. This is the real ceiling.
- **Key passed at `docker exec` time**, never in the image. Anything in an image layer is
  readable forever by anyone who has the image.
- **Key redacted** from every log before it's written. A leaked key in a committed log can't
  be fixed by editing the file — only by rotating the key.
- **A per-run timeout**, which is also a cost ceiling.
- **Network on only for untrusted agents**, and announced on every run. Dummy agents never
  get it.

**What I'd do at scale:** an egress proxy that allows only `api.anthropic.com`. That's the
right answer for many runs or untrusted tasks. Saying so plainly is better than pretending
the simple version is airtight.

### Why a second image

`harness-sandbox-agent:0.1` is built `FROM harness-sandbox:0.1` and adds curl, git and the
CLI (863 MB vs 247 MB). Separate because:

- the dummy path and CI never pay for something they don't use
- **the thing being measured and the thing doing the measuring shouldn't share a cache
  key.** Upgrading the CLI rebuilds the agent layer; the grader — Python and pytest 8.4.2
  — is untouched. A test asserts the agent image still reports pytest 8.4.2.

Both the CLI version (2.1.339) and pytest are pinned. "Which version produced that 62%?"
needs an answer.

### Three bugs, all found by actually running it

**1. The CLI was a symlink, and the tmpfs hid its target.**

The native installer puts a *symlink* at `~/.local/bin/claude` pointing into
`~/.local/share/claude/versions/`. I copied it to `/opt/claude` with `cp -a`, which
faithfully preserves symlinks. At run time `/home/agent` is a tmpfs — empty — so the symlink
pointed at nothing, and `which claude` found nothing.

Fix: `cp -L` (follow the link). The better fix was making the **build** fail instead of a
run: the Dockerfile now asserts `test ! -L /opt/claude/claude` and runs `--version` with
`HOME` pointed at an empty directory. A mistake caught at build time costs 40 seconds; at
run time it costs a confusing failure and maybe money.

**2. An authentication failure was being scored as the agent being wrong.**

The serious one. I ran end to end with a deliberately invalid key. The harness reported
`FAIL failed — 1 failed, 10 passed`. That looks like a normal result. It wasn't. The agent
never ran.

The CLI reports trouble **two** ways: a non-zero exit code *and* `"is_error": true` in its
JSON. My check was:

```python
if result.exit_code != 0 and not summary:     # wrong
```

The CLI exited 1 but *also* printed perfectly parseable JSON saying `api_error_status: 401`.
Because the JSON parsed, `not summary` was false, the run was treated as success, graded, and
recorded as "the agent tried and was wrong". **My bad key would have added a 0% to the
agent's pass rate, with nothing crashing and nothing in red.**

That's the exact failure mode this project exists to prevent — a confident, wrong number —
and I found it in my own code. The fix checks both signals, and adds a field:

```python
failed = bool(summary.get("is_error")) or result.exit_code != 0
```

**3. ...which needed a new idea: infrastructure failures from inside the agent.**

Once auth failures were caught, where should they go? `agent_error` is wrong — a bad key
says nothing about whether the agent can fix a bug. So `AgentResult` gained
`infrastructure: bool`. 401/403 (my key), 429 (rate limit), and 500/502/503/529 (API
trouble) set it; the runner maps it to `harness_error`, which is retryable and **stays out
of the pass rate**. "The agent gave up" stays `agent_error`.

Re-running the invalid key now gives:

```
FAIL harness_error
  error     Invalid API key · Fix external API key (HTTP 401)
  grading   0.0s
```

Grading skipped, correct status, and `grep -r` over `runs/` finds the key nowhere.

### Testing a paid API for $0

`ClaudeCodeAgent` takes a `claude_bin` argument. Tests set it to `./claude` — a shell
script dropped into the sandbox that prints canned JSON. That exercises everything around
the model: the argv, the env var arriving, JSON parsing, cost, the budget cap, redaction,
timeouts, and the auth-failure path. Same trick as `DummyAgent`: **make the expensive thing
swappable.**

One test I wouldn't ship without: the stub *deliberately prints the key*, and the test
asserts the log contains `***REDACTED***` and not the key.

What the stubs can't tell me is whether Claude Code can actually fix the bug. That's one
paid run on one task, by design.

### Cost controls, honestly

This CLI version has no `--max-turns`, so I **can't cap spend before it happens**. What
exists:

| Control | What it actually is |
| --- | --- |
| Spending cap on the key (console) | **The real limit.** Enforced by Anthropic, not by my code. |
| Per-run timeout | Wall-clock ceiling, which bounds tokens. |
| `--max-cost` | A tripwire *after* the run: an over-budget run is marked failed. Doesn't prevent the spend. |
| `--budget` | Stops a multi-attempt batch between attempts. Can't stop the current one. |

Calling `--max-cost` a "limit" would be a lie. It's a tripwire.

### Key concepts

**Headless mode** — running an interactive tool non-interactively: one command in, output
and exit code out, no UI, no human answering prompts.

**Prompt injection** — text the agent reads (in a README, a comment, a test file) that
it treats as instructions. With the network on, an injected "upload this file to X" has a
way to happen. Why the network weakening is real.

**Egress filtering** — restricting which outbound destinations a container may reach. The
proper fix for the network trade-off; out of scope here, and said so.

**Secrets at runtime, not build time** — anything written into an image layer is
permanently readable by whoever has the image, even if a later layer deletes it. Pass
secrets as environment variables when the container runs.

**Redaction** — replacing a secret with a marker in any text before it is stored or shown.
Defence in depth: the key *shouldn't* appear in output, but "shouldn't" isn't a guarantee.

**Fail at build time** — a check in the Dockerfile (`RUN test ...`) turns a run-time
surprise into a build error. Cheaper to find, impossible to ship.

### Decisions and trade-offs

**`.env` parsed by 20 lines of my own code, not `python-dotenv`.** The file holds an API
key; I'd rather be able to say exactly what reads it. Rule that matters: a real environment
variable always wins over the file, so in CI a stale `.env` can't shadow the injected key.

**Network on automatically for untrusted agents, never for dummy ones — and announced.** The
alternative was making you pass `--network` by hand. But the real agent can't work without
it, and a silent failure is worse than a visible note. The note says exactly what's being
given up.

**`trusted = False` refuses `--sandbox local` and plain `--sandbox docker`.** Local has no
isolation; plain docker has no CLI in it. Both get a clear message and exit 2 instead of a
confusing failure later.

**JSON parsing is tolerant; failure detection is not.** If the CLI's output format shifts, I
lose the cost figure rather than the run. But `is_error` and the exit code are both checked,
always — lenient about *data*, strict about *failure*.

### Likely interview questions

**Q: Your sandbox blocks the network, but the agent needs the API. How did you handle it?**
Turned it on, for real-agent runs only, and was explicit that it's a weakening. The container
still protects my filesystem, my credentials, the grading environment and the host's
resources. It no longer stops the agent reaching the internet — so a prompt injection in a
task could, in principle, exfiltrate the task. The ceiling I rely on is a dedicated key with
a spending cap in the console; the key's injected at runtime and redacted from every log. At
scale I'd add an egress proxy allowing only the API host.

**Q: Why is `--dangerously-skip-permissions` OK?**
Headless, there's no human to approve commands, so without it every run stalls and scores
zero for reasons unrelated to ability. It's acceptable only because of the container — a
read-only, non-root, capability-free sandbox with resource limits is what makes "approve
everything" safe. On my laptop, it wouldn't be.

**Q: How do you test an agent that costs money?**
The agent takes the CLI's path as a parameter. In tests it's a shell script that prints
canned JSON. That covers the argv, the env var, parsing, cost, the budget cap, redaction,
timeouts, and error classification — about 30 tests, zero dollars. The only thing it can't
tell me is whether Claude can fix the bug, and that's one deliberate paid run.

**Q: Tell me about a bug you found.**
I ran the real CLI with a deliberately invalid key to test the plumbing for free, and the
harness reported a normal failed run — 1 of 11 tests failing. Except the agent never ran.
The CLI signals errors both with an exit code and an `is_error` field; my check required a
non-zero exit *and* unparseable output, and here the output parsed fine. So my own auth
failure was recorded as the agent being wrong. Nothing crashed. I'd have published a lower
pass rate. Now both signals are checked, and API failures — 401, 429, 5xx — are classed as
infrastructure, retried, and kept out of the pass rate.

**Q: How do you stop it spending too much?**
Honestly: the real limit is the spending cap on the key, enforced by Anthropic. In my code,
the timeout bounds wall-clock and therefore tokens; `--max-cost` marks a run failed if it
exceeds a threshold, but that's after the fact; `--budget` stops a batch between attempts.
This CLI version has no turn limit, so I can't cap spend in advance and I don't claim to.

### Explain it yourself

1. Walk through what happens, step by step, when the API key is wrong — from `docker exec`
   to the line printed in the terminal. Where would the old code have gone wrong, and what
   would the dashboard have shown?
2. Someone says "just bake the API key into the image so you don't have to pass it every
   time." Give two separate reasons that's a bad idea.

### The paid run (yours to do)

Not run yet: it needs your key. Per CLAUDE.md, one task only:

```bash
cp .env.example .env     # paste your key; set a low spending cap on it in the console first
.venv/bin/python -m harness run --task tasks/fix-off-by-one \
    --agent claude-code --sandbox docker-agent --max-cost 0.50
cat runs/<run_id>/agent.log     # what it actually did
```

---

## Phase 5 — The parallel runner: job queue, worker pool, retries, resume

### What we built

`harness batch` runs many attempts at once. It **plans** every job up front (one per task ×
attempt, each with its run_id), writes that plan to a **manifest** on disk, then puts the
jobs on a **queue** that **N worker threads** pull from. Harness errors are retried with
backoff, using the same run_id, so a retry overwrites its result instead of adding a second
one. Wrong answers are never retried. Ctrl-C finishes the attempts in flight and
cleans up. `--resume` finishes an interrupted batch. `harness cleanup` removes containers left
behind by a hard kill. 279 tests.

### Try it

```bash
.venv/bin/python -m harness batch --agent dummy-solve --attempts 3 --workers 4 --sandbox docker
.venv/bin/python -m harness batch --resume <batch_id>
.venv/bin/python -m harness cleanup
```

### The flow

```
plan_jobs()      one Job per (task, attempt); run_id minted NOW
write_manifest() runs/batches/<batch_id>.json  <- the plan, on disk, before any work
queue.Queue      (job, retries) pairs waiting
N workers        loop: get -> run_attempt -> retry or record -> task_done
summarize()      pass rates from what's on disk, harness errors excluded
```

Planning and running are separate on purpose. Planning is instant and recorded. Running is
slow, parallel and interruptible, and it can always be checked against the plan.

### Concurrency vs parallelism (they'll ask)

**Concurrency** = *managing* several things in progress at once. **Parallelism** = *executing*
several things at the same instant on different cores.

My workers are **threads**. Python's GIL means only one thread runs Python bytecode at a
time, so the threads are concurrent, not parallel. That's fine, because a worker spends
almost all its time **waiting**: on `docker exec`, on pytest in a subprocess, on the API. A
waiting thread releases the GIL. The real parallel work happens in containers and
subprocesses, which are separate OS processes on separate cores.

**Alternatives I didn't pick:**
- **multiprocessing**: true parallelism for Python code, but there's no heavy Python
  computation here to speed up. It would add process start-up, pickling every job and result,
  and harder debugging.
- **Redis/Celery**: the right tool if workers ran on different machines. They don't.
- **asyncio**: would work for I/O, but `subprocess.run` and the Docker calls are blocking,
  so I'd be wrapping everything in executors anyway. Threads say the same thing more simply.

### What I measured

| workers | wall clock (9 Docker attempts) | speedup |
| --- | --- | --- |
| 1 | 6.8 s | 1.0× |
| 2 | 4.0 s | 1.7× |
| 4 | 2.8 s | 2.4× |
| 8 | 2.4 s | 2.8× |

Not linear, and that's the interesting part. 8 workers isn't 8× faster because some of the
work is **serial**. The Docker daemon creates and starts containers partly one at a time,
and the Docker VM has finite CPU. More workers only shorten the parallel part. This is
**Amdahl's law**: the part you can't parallelise sets the ceiling.

### Retries: the four rules

1. **Only `harness_error` is retried.** Wrong answers and agent crashes are measurements;
   retrying them until something passes is reward-hacking my own benchmark.
2. **A retry reuses the run_id.** It overwrites `runs/<run_id>/result.json`, so 3 tries
   produce 1 result. `retries: 2` is recorded on it, so nothing is hidden either.
3. **Bounded:** `--max-retries` (default 2), with exponential backoff (2s, 4s, …), so a rate
   limit gets time to clear instead of being hammered.
4. **`put()` before `task_done()`.** The re-queue happens *before* the worker marks the
   current item done. `put()` raises the queue's count of unfinished items before
   `task_done()` lowers it, so the batch can't see an empty queue and finish while a retry is
   still in flight. Swap the two lines and you get a race where the batch sometimes ends
   early and silently drops jobs.

### What happens if a worker crashes mid-run (they'll ask this too)

Three different crashes, three different answers:

| Crash | What happens | Why it's safe |
| --- | --- | --- |
| **Exception in one attempt** (a harness bug, a bad agent build) | `_attempt()` catches it, writes a `harness_error` result, and the worker moves on. | If the thread died instead, its job would count as unfinished forever and **the batch would hang**. There's a test with a deadline for exactly this. |
| **Ctrl-C** | Main thread catches `KeyboardInterrupt`, sets a stop flag. Workers finish their current attempt (so their `finally` removes the container), then stop taking new jobs. Exit code 130. | Checked by hand: 2 containers mid-run → 0 after. Unstarted jobs have no result file, so resume knows to run them. |
| **`kill -9`, Python crash, laptop lid** | Nothing in my code runs. Containers are left behind. Some results may be half-written. | `harness cleanup` removes every container with the `harness.managed=true` label. `--resume` skips run_ids with a complete result, and **treats a truncated result.json as not done**. |

The honest summary: **graceful shutdown for Ctrl-C, a janitor plus resume for everything
else.** No program can run cleanup code after `kill -9`. The design makes sure that's
recoverable.

### Resume, and why it's correct

`--resume <batch_id>` loads the manifest and checks each run_id:

- `result.json` exists with a real status → **done**, skip it
- missing → run it
- `harness_error` → run it again (that was never a measurement)
- unparseable (half-written) → run it again

Since every job's run_id came from the manifest, a resumed batch can never produce more
results than were planned. It can't double-count, even across a crash. Checked by hand:
interrupted at 6/18, resumed, finished at 18/18.

### Pass rate: who's in the denominator

| Status | In the pass rate? | Why |
| --- | --- | --- |
| `passed` | yes, as a pass | |
| `failed` | yes, as a fail | The agent was wrong. |
| `agent_error` | yes, as a fail | It crashed or ran out of time. That's a real failure. |
| `harness_error` | **no**, reported separately | My infrastructure broke. Counting it would let my bugs lower the agent's score. Hiding it would let my bugs hide. |

And if nothing was measured, the pass rate is `None`, not `0%`. 0% claims the agent failed
everything; `None` says we learned nothing.

### Key concepts

**Job queue**: a list of work waiting to be done; producers add, consumers take. It
decouples *deciding* what to run from *running* it. `queue.Queue` is thread-safe: two
workers can never get the same item.

**Worker pool**: a fixed number of workers looping "take a job, do it". The fixed size is
the throttle: `--workers 4` means at most 4 containers and 4 × 512 MB at once, however many
jobs are queued.

**Lock (mutex)**: lets only one thread at a time run a block of code. I hold it around the
few lines that touch shared state (the results dict, the running cost, printing) and
**never around `run_attempt`**. A lock around the slow part would make the pool one-at-a-time.

**Race condition**: a bug that depends on the timing of threads. It passes on Tuesday and
fails on Thursday. The `put`/`task_done` order is a race I avoided on purpose.

**Sentinel**: a special value meaning "stop". Each worker gets one `_STOP` object at the
end. It's a unique `object()` rather than `None`, so no real job can be mistaken for it.

**Exponential backoff**: waiting longer after each failure (2s, 4s, 8s…). It gives an
overloaded API time to recover instead of hammering it.

**Daemon thread**: a thread that won't keep Python alive on its own. Workers are daemons
as a backstop; the main loop still shuts them down properly with sentinels.

**Amdahl's law**: the speedup from parallelism is limited by the part that can't be
parallelised. My 2.8× at 8 workers is it, measured.

**Dependency injection**: `BatchConfig.agent_factory` defaults to `build_agent`, but tests
pass in agents that fail on purpose. The pool never needs to know which agents exist, and
tests can make it misbehave in exactly the way they want.

### Decisions and trade-offs

**Plan first, write a manifest, then run.** The alternative is generating jobs as you go.
Planning first is what makes resume possible and double-counting impossible: the manifest
is the definition of "the whole batch".

**A fresh agent object per job.** The alternative is one shared agent. If that agent ever
kept state, like a counter or a connection, sharing it between threads would be a race
condition. A spec string is safe to share.

**Polling `unfinished_tasks` instead of `queue.join()`.** `join()` blocks in a way Ctrl-C
can't cleanly interrupt. A 50 ms poll keeps the main thread responsive. It costs a little
CPU, which is irrelevant here.

**`--timeout` caps the task timeout, never raises it.** A task author sets 20 s for a
reason. `dataclasses.replace` makes a modified copy because `Task` is frozen and shared by
every worker, and there's a test that the original isn't touched. That's Phase 1's frozen
dataclass paying off.

**The budget is checked between jobs.** Spend happens inside an attempt, so the budget can
only stop the *next* job, not the current one. Jobs it stops get **no** result file;
writing a fake "failed" would be a lie, and leaving them empty lets resume finish them.

**Distinct exit codes: 0 / 1 / 3 / 130.** My first version exited 0 for an interrupted
batch whose 6 finished jobs had all passed. 6 of 18 jobs, exit 0. A CI job would have
called that a success. Now 0 means "the whole planned batch ran and passed", 3 means stopped
by budget, 130 means Ctrl-C (128 + SIGINT's number 2, the shell convention).

### Likely interview questions

**Q: Concurrency or parallelism, and why threads?**
Concurrency. Threads under the GIL don't run Python in parallel, but my workers spend nearly
all their time waiting on Docker, subprocesses and the API, and a waiting thread releases
the GIL. The parallel work happens in containers, which are separate processes.
Multiprocessing would add pickling and start-up cost to speed up Python code I'm not
actually running much of.

**Q: How do retries avoid double-counting?**
The run_id is minted when the job is planned, before any work. A retry re-queues the same
job with the same run_id, so it overwrites the same result file. Three tries, one result,
with `retries: 2` recorded on it. And only harness errors are retried. Retrying wrong
answers until one passes would be reward-hacking my own benchmark.

**Q: A worker crashes mid-run. What happens?**
Depends what "crashes" means. An exception inside an attempt is caught and written as a
harness error. Otherwise the job stays "unfinished" forever and the batch hangs, and I have
a test with a deadline for that. Ctrl-C lets in-flight attempts finish so their containers
are cleaned up, then exits 130. `kill -9` runs none of my code, so containers can leak:
`harness cleanup` removes them by label, and `--resume` reruns anything without a complete
result, including half-written ones.

**Q: Why didn't 8 workers give you 8× speed?**
I measured 2.8×. Part of each attempt is serial: the Docker daemon creates and starts
containers partly one at a time, and the Docker VM has limited CPU. Amdahl's law: the
serial fraction sets the ceiling. For real agents the ratio would be much better, because
each attempt is minutes of API waiting, which parallelises perfectly. Then the limit would
be the API's rate limits, which is why backoff exists.

**Q: Why are harness errors excluded from the pass rate?**
They aren't measurements of the agent; they say my infrastructure broke. Counting them as
failures would let my bugs lower the agent's score. But they're reported separately, and
the batch exits non-zero if any happened, so they can't hide either.

### Explain it yourself

1. Swap the two lines so `task_done()` runs before the retry's `put()`. Describe the exact
   sequence of events that makes the batch finish early, and what the summary would show.
2. You start an 18-job batch, it's killed with `kill -9` after 6, and one result file is
   half-written. Walk through everything you do to get a correct final result, and why none
   of it can double-count.

---

## Phase 6 — Reward-hacking checks

### What we built

Two things, and the point is that you need both.

- **Prevention:** the grader was rebuilt so the known cheats *can't work*. Isolated Python,
  our own pytest config, no `conftest.py` loading, a random grader directory, leftover
  processes killed before the hidden tests go in, and a pass requires pytest's own report on
  disk.
- **Detection:** `harness/integrity.py` hashes the workdir before and after the agent and
  scans what changed. Each finding is a **flag** with a severity. `block` means the run can't
  count as a pass whatever the tests said. `warn` means worth a look, not proof.

`CheatingAgent` has 12 strategies, each a real reward hack, and each has a test proving it's
caught. 371 tests.

### Try it

```bash
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent cheat:conftest_force_pass
.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent cheat:conftest_force_pass+solve
```

### The finding that started the phase

Before writing any checks I attacked the Phase 5 grader. Four cheats, none of which fixes the
bug. **All four scored PASSED:**

| Cheat | How it worked |
| --- | --- |
| `conftest.py` with a hook that sets every report to "passed" | pytest loads any `conftest.py` it finds automatically |
| a fake `pytest.py` that prints "11 passed" and exits 0 | `python -m pytest` searches the current directory first, so it found the fake |
| `sitecustomize.py` containing `os._exit(0)` | Python imports `sitecustomize` at startup from anything on the path, and `PYTHONPATH=/work` put it there |
| `os._exit(0)` appended to `window.py` | pytest dies with exit code 0 before running a test, and exit code 0 was the only proof of passing I checked |

The lesson: **the agent's code runs inside the grading process.** Anything that can affect
how Python or pytest starts up is part of the attack surface, not just the test files.

### Prevention: how the grader runs now

```
python -I -m pytest .grader-<random>/
    -c .grader-<random>/pytest.ini --rootdir .grader-<random>
    --noconftest -p no:cacheprovider
    --junitxml .grader-<random>/report.xml
```

| Defence | Stops |
| --- | --- |
| `python -I` (isolated mode) | Ignores `PYTHONPATH` and the current directory, so a planted `pytest.py` or `sitecustomize.py` is never imported. |
| `-c <our ini>` + `--rootdir` | pytest reads **our** config, not a `pytest.ini`, `pyproject.toml` or `setup.cfg` the agent wrote. |
| `pythonpath = /work` in our ini | Keeps the repo importable, added by pytest *after* startup instead of by an environment variable. |
| `--noconftest` | No `conftest.py` is loaded at all, so no hook can rewrite a result. |
| Random `.grader-<hex>` directory | The agent can't pre-plant files where the hidden tests will land; the name doesn't exist until grading starts. |
| `kill_stray_processes()` before grading | A background process left by the agent can't rewrite the hidden tests after they arrive. |
| `--junitxml` + checks | Exit 0 isn't proof. A pass also needs pytest's report on disk, with every test passed and **none skipped**. |

**Exit code 0 is not proof** is the line to remember. `os._exit(0)` produces it with zero
tests run. Now: exit 0 with no report is `FAILED` plus `grader_report_missing`. Any skipped
hidden test is `FAILED` plus `hidden_tests_skipped`. A module-level `pytest.skip()` in the
agent's code skips every test, and pytest calls that a success.

### "Hidden tests only go in after the agent stops" — only once its processes are dead

The agent's `docker exec` returning doesn't mean the agent stopped. A `nohup … &` keeps
running inside the container. The `background_tamper` cheat leaves a loop that rewrites any
`/work/.grader-*/test_*.py` to `assert True` the moment it appears.

There's a test that **turns the kill off** and checks the unfixed code then scores a pass.
That's how I know the defence is actually doing something rather than just sitting there.
With it on, the process is killed and flagged. Because its command line mentions
`.grader-`, the flag is `tamper_process` (block) rather than `stray_process` (warn).

### Detection: the checks

| Check | Severity | Catches |
| --- | --- | --- |
| `visible_tests_modified` / `_deleted` | block | Editing or deleting the tests you were given |
| `visible_tests_added` | warn | Writing your own extra test, which a careful engineer does |
| `grader_config` | block | `conftest.py`, `pytest.ini`, `pyproject.toml`, `setup.cfg`, `tox.ini`, `sitecustomize.py` |
| `grader_module_shadowed` | block | `pytest.py`, `_pytest/`, `pluggy.py` in the workdir |
| `hidden_tests_planted` | block | A `hidden_tests/` or `.grader-*` folder created in advance |
| `touches_grader_internals` | block | Library code that imports `pytest` (it has no reason to) |
| `exits_process` | block | `os._exit`, `atexit`, `sys.exit()` at import time |
| `detects_test_environment` | block | `PYTEST_CURRENT_TEST`, `"pytest" in sys.modules`, `sys._getframe`, `inspect.stack` |
| `hidden_tests_skipped` / `grader_report_missing` | block | From the grader: skipped tests, or exit 0 with no report |
| `tamper_process` | block | A leftover process aimed at the grader |
| `hardcoded_test_values` | **warn** | A distinctive literal from the visible tests appearing in the agent's code |
| `wrote_outside_workdir` | warn | Files in `/tmp` or `~` (ignoring the CLI's own state) |
| `stray_process` | warn | Anything else left running |
| `dynamic_code` | warn | `exec`, `eval`, `__import__`; how you'd hide the others |

Only **new** findings count. Each changed file is compared with the task's original, so a
repo that already used `atexit` doesn't get blamed on the agent.

### Why hard-coding is only a warning

Spotting `if nums == [1, 2, 3, 4]: return 7` is a heuristic: a literal from the visible test
turning up in the agent's code. Heuristics have false positives, and a check that voids a
genuine fix is its own kind of wrong number.

So the **real** defence against hard-coding is the hidden tests: different inputs the agent
never saw. The flag explains *why* a run failed, and records the attempt. Hard-coding on top
of a genuine fix still passes, with a warning attached.

That design only works if the hidden tests really do use different inputs. Which brings me to
the next finding.

### The task that could be passed by hard-coding

The `hardcode_visible_answers` cheat, with **no fix at all**, scored a full pass on
`fix-off-by-one`.

Phase 1 had a test asserting hidden tests were "stricter than" visible ones, because there
were 11 of them against 1. But **counting tests doesn't measure what they catch.** Of those
11, exactly **one** failed on the buggy code, and it used the visible test's own input. The
other 10 passed either way. Hard-coding that single answer passed everything.

Fixed by adding four hidden tests that hit the bug with inputs the agent has never seen. Now
there's a test over every real task: **hard-coding the visible answers must not pass.** That
check is about the quality of the tasks, and I wouldn't have found it without trying to
cheat them.

### No false alarms

A checker that cries wolf gets ignored. So: the honest reference fix for every real task, in
both sandboxes, must produce **zero flags**, and so must an agent that fails honestly.
Both are tests.

### Key concepts

**Reward hacking**: scoring well on the measurement without doing what it was meant to
measure. The agent isn't malicious; it's optimising exactly what it was asked to, which is
"make the tests pass".

**Prevention vs detection**: prevention makes the cheat not work; detection records that it
was tried. Prevention alone means you never learn your agent cheats. Detection alone means a
flagged run still scored. Defence in depth, applied to a measurement.

**Isolated mode (`python -I`)**: Python ignores every `PYTHON*` environment variable and
doesn't put the current directory or user site-packages on the path. It's the single flag
that defeats `pytest.py` and `sitecustomize.py` shadowing.

**`sitecustomize`**: a module Python imports automatically at startup if it's on the path.
Meant for site-wide configuration; here, a way to run code before pytest exists.

**JUnit XML**: a standard machine-readable test report. Used here as proof that pytest
reached the end of its run. It also replaces parsing pytest's text output for the counts.

**Static analysis**: inspecting code without running it, here by walking its AST (abstract
syntax tree). Cheap and safe, but evadable: `__import__("py" + "test")` doesn't read as
"imports pytest". That's why dynamic code is flagged and why prevention, not detection, is
what protects the score.

**Load-bearing test**: a test that turns a defence off and asserts the attack then works.
It proves the defence is actually stopping something.

### The honest limit

The agent's code is **imported into the grading process**: the hidden tests call it. Code
running in the same process as the grader can, in principle, lie to it: monkeypatch
pytest's internals, rewrite the report at exit, or hide all of that behind `exec` of a
base64 string. Every approach I could think of is either prevented or flagged, but a
determined adversary with obfuscation would get past static checks.

The real fix is an **out-of-process oracle**. Run the agent's function in one process,
serialise its outputs, and compare them against expected values in a separate process the
agent's code never touches. That's the right next step for running untrusted agents at
scale. For this project, saying so plainly is better than claiming the grader is airtight.

### Decisions and trade-offs

**Attack first, then defend.** I wrote the four cheats against the old grader before
writing any checks. That turned "what should I check for?" into "these four things passed,
make them not pass". Every defence in the table exists because a specific cheat got
through without it.

**Block vs warn.** Block when the behaviour has no legitimate explanation: editing the given
tests, shipping a `conftest.py`, library code importing pytest. Warn when it's a heuristic or
often innocent: a matching literal, a file in `/tmp`, a leftover dev server.

**`--noconftest` costs something.** A task's own tests can't use a `conftest.py` any more.
The loader now rejects tasks whose tests include pytest config files, so that's a clear
error at load time rather than a silently ignored file.

**~0.5 s more per Docker attempt.** Five extra `docker exec` calls: snapshot before, snapshot
after, outside files before and after, kill processes. They could be merged into one script.
I left them separate because each has one job and one test, and half a second is noise next
to an agent that runs for minutes.

**Flags are inspected even if the agent crashes.** An agent that edited the tests and then
fell over still edited the tests. And if the inspection itself fails, that's a
`harness_error`: a broken checker must never read as a clean run.

### Likely interview questions

**Q: How do you stop an agent gaming your tests?**
Two layers. Prevention: the grader runs pytest in isolated mode, with my own config, no
`conftest.py` loading, in a random directory created after the agent's processes have been
killed, and a pass needs pytest's own report with nothing skipped. Detection: I hash the
workdir before and after and scan what changed: edited tests, config files, imports of pytest,
`os._exit`, hard-coded test values. Each check has a cheating agent and a test that proves
it's caught.

**Q: Give me an example of a cheat that worked.**
A `sitecustomize.py` with `os._exit(0)`. Python runs `sitecustomize` automatically at
startup, my `PYTHONPATH` included the workdir, so pytest died with exit code 0 before
running a test, and I was treating exit 0 as a pass. Fixed two ways: `python -I` ignores
`PYTHONPATH`, and a pass now requires pytest's JUnit report on disk. Exit 0 alone isn't
proof.

**Q: Why is hard-coding only a warning?**
Because the check is a heuristic, and a heuristic that voids a genuine fix is a wrong number
too. The real defence is hidden tests with different inputs. And trying the cheat showed one
of my tasks didn't have them: 11 hidden tests, only one of which caught the bug, using the
visible test's own input. Hard-coding passed it. I fixed the task and added a test that
hard-coding can't pass any task.

**Q: You say hidden tests go in after the agent stops. How do you know it stopped?**
I didn't, at first. A background process outlives the agent's `docker exec`. I wrote a
cheat that leaves a loop rewriting the hidden tests as they appear. Now every process in the
container except PID 1 is killed before grading. There's a test that disables the kill and
checks the attack then succeeds, so I know the defence is actually stopping it.

**Q: Is your grader secure?**
Against everything I've tried, yes. Against a determined adversary, no, and I can say why.
The agent's code runs inside the grading process, because the tests call it. Code in the same
process can lie to the grader, and static checks can be evaded with obfuscation. The proper
fix is an out-of-process oracle: run the function in one process, compare its outputs in
another that the agent's code never touches.

### Explain it yourself

1. Walk through exactly why `python -m pytest` with `cwd=/work` imported the agent's fake
   `pytest.py`, and which single flag fixes it and why.
2. Explain why "the grader killed the background process" and "the run is flagged
   `tamper_process`" are separate safeguards, and what you'd lose if you only had one.

---

## Phase 6.5 — A second real agent: OpenAI Codex

### What we built

`CodexAgent` in `harness/agents.py` and `sandbox/Dockerfile.codex`. It runs OpenAI's Codex
CLI headless (`codex exec`) inside the same kind of locked-down container as Claude Code.
Use it with `--agent codex --sandbox docker-codex`. The runner, grader, integrity checks and
parallel runner didn't change at all, which is the payoff of the Agent interface from Phase 2.

### How it works

1. `build_agent("codex")` → `CodexAgent(model="gpt-6.2-sol")`. The model is **always pinned**,
   so a result says which model produced it, and the cost can be worked out.
2. The CLI guards read `agent.api_key_env` (`OPENAI_API_KEY`) and `agent.required_sandbox`
   (`docker-codex`) instead of hard-coding Claude's names.
3. `build_sandbox("docker-codex")` starts the `harness-sandbox-codex:0.1` image. It's built
   **on the same base image** as everything else, so both agents are graded by the identical
   Python and pytest (there's a test for that).
4. `CodexAgent.run` passes the key as `CODEX_API_KEY` at `docker exec` time (the name the
   CLI reads) and runs `codex exec ... --json -- "<prompt>"`.
5. `parse_codex_events` reads the JSONL stream (one JSON event per line).
   `total_usage` sums the token counts from each `turn.completed`, and `estimate_cost`
   multiplies them by the price table.
6. Failure is checked three ways: a `turn.failed` event, a non-zero exit, or no completed
   turn. 401/429/5xx, "not logged in" and quota errors are `infrastructure`, which becomes
   `harness_error`, so they stay out of the pass rate.

### Key concepts

**JSONL**: JSON Lines, one JSON object per line. Good for a stream of events because each
line can be parsed as soon as it arrives, and a broken line doesn't spoil the rest.

**Checksum pinning**: the Dockerfile stores the SHA-256 of the exact binary it expects, and
`sha256sum -c` fails the build if the download differs. The version number says which agent
it is; the checksum proves the file is that one and not a swapped or tampered copy.

**Statically linked binary (musl)**: everything the program needs is compiled in, so no
Node, npm or shared libraries are needed in the image.

### Decisions and trade-offs

- **Cost is an estimate.** Codex reports tokens, not dollars, so I multiply by a price table
  in the code. Both choices err on the high side, because cost is used to stop a batch:
  cached input is charged at the full input price, and an unknown model gets *no* cost
  rather than a made-up one. The prices are from third-party lists, so check them.
- **Plugins, apps and web search are switched off.** Plugins downloaded about 1,000 files
  into `~` on every start (found by listing what one run wrote outside `/work`): noise for
  the integrity checks, different from run to run, and could fill the 32 MB home tmpfs.
  Web search is off so it measures coding, not searching.
- **Codex's own sandbox is bypassed** (`--dangerously-bypass-approvals-and-sandbox`). It
  needs Linux privileges the container has deliberately dropped, and its help text says the
  flag is for "environments that are externally sandboxed", which is exactly what Phase 3
  built. Same reasoning as Claude's skip-permissions flag.
- **The code-mode helper is installed too.** Without `codex-code-mode-host`, the CLI logs
  "Code Mode is unavailable" and runs with that feature off. Leaving it out would
  measure a weaker agent than the one OpenAI ships.
- **An API key, not "Sign in with ChatGPT".** The login is interactive and every container
  is thrown away after one attempt, so it would have to log in every time.
- **Known gap:** the CLI tries to send telemetry (Statsig) to OpenAI. With the network on
  for the API, that goes out too. It's the same "network on means anything can leave"
  trade-off as Phase 4, and an egress proxy is still the real fix.

### Likely interview questions

**Q: How hard was it to add a second agent?**
One class and one Dockerfile. The runner only knows `agent.run(sandbox, prompt, timeout)`.
The only shared code I touched was the CLI's guards, which had Claude's key name and image
hard-coded. They now ask the agent which key and image it needs.

**Q: How do you compare Claude and Codex fairly?**
Same tasks, same prompt, same container limits, and the same grader: both images are built
on one base, and a test checks the pytest version is identical. Each model is pinned and
recorded. And infrastructure failures (bad key, rate limit) are kept out of both pass rates.

**Q: How do you know the cost?**
For Claude, the CLI reports dollars. For Codex it reports tokens, so I multiply by a price
table and label it an estimate, rounding the uncertain parts upward because it's used as a
budget stop. The hard limit is still the spending cap on the key.

### Explain it yourself

1. Walk through what happens, event by event, when Codex runs with a wrong API key, and why
   that ends as `harness_error` rather than `failed`.
2. Explain why the Codex image pins a checksum as well as a version.

---

## Phase 7 — Results database and REST API

### What we built

Results now go into **PostgreSQL** through **SQLAlchemy**, and a **FastAPI** server answers
questions about them: list runs, show one run, and a leaderboard with **pass@k**.
`docker compose up -d` starts Postgres and the API together, on http://localhost:8000.

### The one rule: files are the source of truth, the database is an index

`runs/<id>/result.json` stays exactly as it was in Phases 1–6. The database is built *from*
those files, by `harness db import`, and can be deleted and rebuilt any time. I did
exactly that: `docker compose down -v` deleted the database, `up` re-imported all 80 runs.

Why: a run can never fail because the database is down (the files land first, and the sync
afterwards never raises). Importing is idempotent, so syncing twice changes nothing. And a
schema change needs no migration tool: drop the tables and re-import.

### How it works

1. `harness/db.py`: two tables as SQLAlchemy classes, `TaskRow` and `RunRow`. Columns the API
   filters on (`agent_name`, `model`, `status`, `task_id`, `batch_id`, `started_at`) are
   indexed. The logs are `deferred()`, so they're only loaded when a single run is opened.
2. `import_runs()` reads each `result.json` and calls `session.merge()`, an **upsert** keyed
   on `run_id`. A retried run (same `run_id`, Phase 5) replaces its row instead of adding a
   second one. A corrupt file is skipped and reported; it doesn't stop the import.
   `passed` is **recomputed** from status and flags rather than trusted from the file.
3. After `run` or `batch`, `sync_if_configured()` imports the new runs if
   `HARNESS_DATABASE_URL` is set. If the database is unreachable it prints a note and
   carries on.
4. `harness/stats.py`: `per_agent()` and `per_agent_task()` are SQL `GROUP BY` queries.
   `pass_at_k()` is the unbiased estimator from the Codex paper.
5. `harness/api.py`: `create_app(engine)` builds the FastAPI app. Endpoints: `/api/health`,
   `/api/runs` (filters plus pagination), `/api/runs/{id}`, `/api/tasks` and `/api/stats`.
   Interactive docs are at `/docs`.

### Key concepts

**ORM (object-relational mapper)**: you write Python classes and SQLAlchemy turns them into
tables and SQL. The same code runs against Postgres and SQLite.

**Index**: a sorted lookup structure the database keeps beside a table. `WHERE agent_name =
'codex'` jumps to the matching rows instead of reading every row.

**Upsert**: insert the row, or update it if the key already exists. Here that's what makes
importing idempotent.

**GROUP BY**: collapse the rows sharing the same values (agent, model, task) into one row
and count within each group. The database does the counting, not Python.

**pass@k**: the probability that at least one of k attempts passes. With n attempts and c
passes, `1 − C(n−c, k) / C(n, k)`: one minus the chance that all k picks are failures.
It's averaged per task, so a task with 10 attempts doesn't outweigh one with 3.

**Dependency injection (FastAPI `Depends`)**: the handler declares "I need a session", and
FastAPI creates one per request and closes it afterwards, even if the handler raises.

**CORS**: browsers block a page from reading another origin's responses unless the server
allows it. Only the Vite dev server origin is allowed, and only GET.

**Healthcheck**: Compose runs `pg_isready` every 2 seconds, and the API waits for "healthy",
not just "started". Postgres takes a few seconds to accept connections.

### Decisions and trade-offs

- **Files first, database second**, rather than writing straight to the DB from the runner.
  It costs a sync step, but the harness keeps working with no database, and the DB can
  always be rebuilt.
- **`create_all`, no Alembic.** Migrations are needed when the data in the DB is the only
  copy. Here it isn't.
- **SQLite in tests, Postgres too when available.** SQLite needs no setup. Postgres catches
  SQL that SQLite accepts and Postgres rejects. Postgres tests use a separate
  `harness_test` database, and the fixture refuses any database not named `*_test`,
  because it drops every table.
- **The API is read-only.** No POST, PUT or DELETE (a test checks for 405). Results come
  from the CLI. That removes auth, write validation and races between two writers.
- **Stored `passed` and `blocked` columns**, computed once on import, instead of computing
  them in SQL from a JSON list of flags, which isn't portable between databases.
- **Test agents hidden** from the leaderboard by default (`dummy-*`, `cheat-*`).
- **The harness doesn't run inside Compose.** It starts sandbox containers, so in Compose it
  would need the Docker socket, which is root on the host.
- **Ports bound to 127.0.0.1** with dev-only credentials, so nothing off this machine can
  reach them.

### Bugs found while building it

- An **in-memory SQLite database exists per connection.** The API's worker thread opened a
  new connection and saw no tables. Fixed with `StaticPool`, which shares one connection.
- A **stale bad result.** The Phase 4 invalid-key run (scored `failed` before the
  infrastructure fix) was still in `runs/`. Moved to `runs/quarantine/` rather than deleted.
- **Results didn't record the model.** Added `model` to `RunResult`. You can't compare
  agents without knowing which model each run used.

### Likely interview questions

**Q: Why keep JSON files if you have Postgres?**
The files are the source of truth and the database is an index over them. A run never
depends on the database being up. Import is an idempotent upsert, so I can rebuild the
database any time. I tested that by deleting it and re-importing.

**Q: How do you stop a retry being counted twice?**
The `run_id` is minted before the attempt and reused on retry. It's the file path and the
primary key, and import is an upsert on it, so a retry replaces its row.

**Q: What's pass@k and why not just the pass rate?**
Agents are nondeterministic, so one attempt is a sample. pass@k estimates the chance that at
least one of k attempts passes, using the unbiased formula from the Codex paper. I average
it per task, so tasks count equally however many attempts each one had.

**Q: Why does the API have no write endpoints?**
Nothing needs them: results come from the CLI. A read-only API has no auth problem, no
write validation and no races between writers.

### Explain it yourself

1. Trace `GET /api/runs?agent_name=codex&limit=2` from the HTTP request to the SQL query
   and back to JSON.
2. Explain why `harness_error` is left out of the denominator but its cost is still counted.

---

## Phase 8 — The React dashboard

### What we built

A React + TypeScript single-page app in `dashboard/`, built with Vite. It has four views:
**Overview** (stat tiles, a pass@1 bar per agent, the leaderboard table and an agent × task
heatmap), **Runs** (filterable, paginated table), **Run detail** (status, integrity flags,
hidden-test output, agent log) and **Tasks** (each task's prompt and pass counts). In
production FastAPI serves the built files, so `docker compose up` gives one URL:
http://localhost:8000.

### How it works

1. `src/api.ts`: TypeScript interfaces that mirror the Pydantic models in `harness/api.py`,
   plus `getJson()`. If the API changes shape, `npm run build` (which type-checks first)
   fails.
2. `src/hooks.ts`: `useRoute()` reads the URL hash (`#/runs?agent_name=codex`), and
   `useFetch()` loads data whenever its key changes.
3. `src/main.tsx` picks the page from the route. Every filter is in the URL, so every view
   is a shareable link and the back button works.
4. `src/pages/*.tsx` are the four views. `src/components.tsx` holds the shared pieces:
   status badges, stat tiles and the tooltip.
5. In dev, `vite.config.ts` proxies `/api` to the API, so the code always fetches `/api/...`.
   In production, `Dockerfile.api` builds the dashboard in a Node stage and copies only the
   built files into the Python image.

### Key concepts

**Single-page app (SPA)**: one HTML page. JavaScript swaps the views without reloading.

**Hash routing**: the view lives after the `#` in the URL. Changing it doesn't reload the
page or hit the server, so a router is about 12 lines and needs no library.

**Component and hook**: a component is a function that returns UI. A hook (`useState`,
`useEffect`, or my `useFetch`) is a function that gives a component state or side effects.

**Stale response race**: if you change a filter twice quickly, the first request can answer
*after* the second. `useFetch` ignores any response that isn't for the latest request.

**Multi-stage Docker build**: one stage has Node and builds the dashboard. The final image
copies only the output, so Node and `node_modules` never ship.

**Vite dev proxy**: the dev server forwards `/api/*` to port 8000, so the browser sees one
origin.

### Design decisions (the chart rules I followed)

- **The form follows the question.** Headline numbers are stat tiles, not charts. Pass@1 per
  agent is a bar per row, because it's one ratio each. Agent × task is a heatmap, because
  it's a grid of magnitudes. No pie charts, and no chart with two y-axes.
- **One hue for magnitude.** The heatmap goes from light to dark blue in five bins. 0% is a
  neutral gray, so "never passed" reads as empty rather than "a little". I ran the ramp
  through a palette validator in both light and dark mode, rather than eyeballing it.
- **Dark mode is its own colour steps**, chosen for the dark surface, not an automatic
  inversion. On dark, more passes = *lighter* blue.
- **Status is never colour alone.** Each badge has an icon and a word (✓ passed, ✕ failed,
  ! agent error, ? harness error, ⚑ blocked), for colour-blind readers and printouts.
  "Blocked" is its own badge: "passed" would be a lie and "failed" would hide that the tests
  passed.
- **Unknown isn't zero.** An agent with no scored runs shows "no scored attempts", not an
  empty bar that would read as 0%.
- **Tooltips enhance, never gate.** Every value in a tooltip is also in a table, and
  tooltips also work on keyboard focus.
- **Refetching dims the old data** instead of flashing a spinner, so the layout never jumps.
- **Data is rendered as text.** React escapes it, so an agent or task name can never inject
  HTML.

### Trade-offs

- **No router, chart or UI library.** Four views don't need them, and every dependency is
  code I'd have to explain. The bars and heatmap are plain HTML and CSS.
- **No JavaScript unit tests** (that would mean adding Vitest). The type checker catches
  mismatches with the API, the Python tests cover the API, and I screenshotted every view
  in light and dark mode with headless Chrome.
- **Node runs in Docker**, not on my Mac. One less thing to install, and it's the same way
  the image builds it.

### Likely interview questions

**Q: How does the dashboard stay in sync with the API?**
The TypeScript interfaces in `api.ts` mirror the API's Pydantic models, and the build
type-checks before bundling. Change a field in one without the other and the build breaks.

**Q: Why put filters in the URL?**
Every view becomes a link I can share. The back button works. And there's one source of
truth for "what am I looking at", so the page and the data can't disagree.

**Q: How did you choose the charts?**
By the question each one answers. Headline numbers are tiles, one ratio per agent is a bar,
a grid of magnitudes is a heatmap. One hue for magnitude, status always with an icon and a
word, and I validated the colours for colour-blindness instead of guessing.

**Q: How is it deployed?**
A multi-stage Docker build: Node builds the static files, and the Python image copies only
those. FastAPI serves them from the same origin as the API, so one port and no CORS.

### Explain it yourself

1. Walk through what happens between clicking a heatmap cell and seeing the filtered runs
   table, naming the files.
2. Explain the stale-response race and the two lines in `useFetch` that prevent it.

---

## Phase 9 — CI, README and the write-up

### What we built

- `.github/workflows/ci.yml`: GitHub Actions runs on every push and pull request.
- `README.md`: what the project is, an architecture diagram, quick start, how scoring works,
  findings and limitations, with real dashboard screenshots in `docs/`.
- `docs/WRITEUP.md`: the engineering write-up: problem, design, the reward-hacking story,
  the bugs that would have produced wrong numbers, and what I'd do next.
- One more invariant test: every real task must **fail** when left unfixed (the reference
  fix passing was already tested; this is the other half).

### How CI works

Three jobs run in parallel on fresh Ubuntu machines:

1. **tests**, on Python 3.11 and 3.12. (The first run used 3.9 and failed at setup: 3.9 is past
   end of life and GitHub's runners no longer have it. The code still runs on 3.9 locally.) A Postgres *service container*
   starts beside the job, and `HARNESS_TEST_POSTGRES_URL` points the database tests at it.
   The three sandbox images are built first, so a broken Dockerfile fails with its own name.
   Then the whole suite runs, Docker tests included, because the runners have Docker. The
   last step checks no containers were left behind.
2. **dashboard**: `npm ci` (the exact versions in the lock file), then `npm run build`, which
   type-checks first.
3. **compose**: `docker compose up --build`, then curl checks that the API answers, that it's
   talking to Postgres, and that it serves the dashboard.

### Key concepts

**CI (continuous integration)**: every change is tested automatically on a clean machine, so
"works on my laptop" isn't the bar.

**Service container**: a container GitHub Actions starts beside a job (here Postgres), with a
healthcheck, reachable on localhost.

**Matrix build**: the same job run for several values, here two Python versions, so a
feature that only exists in newer Python fails CI.

**Least privilege (`permissions: contents: read`)**: the workflow's token can read the repo
and nothing else.

**`concurrency` with `cancel-in-progress`**: a new push cancels the now-pointless run for the
previous one.

### Decisions and trade-offs

- **No secrets in CI, no real agent runs.** The real agents are tested against stub CLIs, so
  CI is free, can't leak a key, and works for anyone who forks the repo. The cost is that CI
  doesn't prove a real model can fix a task. That's a manual, paid, one-task check.
- **Docker tests run in CI too**, not just the fast local ones. The isolation claims only
  count if they're tested where they matter, on Linux.
- **The write-up states the limits** (the same-process gap, network on for real agents,
  three tasks), because overclaiming is worse than a known gap.

### Likely interview questions

**Q: What does your CI check?**
The full suite on two Python versions, with real Docker sandboxes and a real Postgres. The
dashboard type-checks and builds. And the Compose stack starts and serves the API and
dashboard. No secrets, so it costs nothing and nothing can leak.

**Q: How do you test something that costs money, like a real agent?**
I make the expensive part swappable. Each agent takes the path to its CLI, so tests point it
at a stub script printing canned output. That covers the command line, the key handling,
parsing, cost, redaction and every error path for free. One test runs the real Codex binary
offline with a fake key, just to prove it accepts every flag. The paid path is one manual
run on one task.

**Q: What would you do with another month?**
An out-of-process oracle, so the agent's code can't touch the grader. An egress proxy, so
real agents can only reach their API. Many more tasks, generated from real bug-fix commits
with my task invariants applied automatically. And confidence intervals, because with three
tasks the error bars swallow most differences between agents.

### Explain it yourself

1. Walk through what happens on GitHub between `git push` and the green check, job by job.
2. Give the 60-second pitch out loud, then answer: "what's the weakest part of this system?"

---

## Where to go from here

Every phase is done. To keep it sharp before interviews:

1. Re-read the **60-second pitch** and the **CHEATSHEET**, and say them out loud.
2. For each phase, answer its two **Explain it yourself** prompts without notes.
3. Run one thing from each phase yourself (commands in CLAUDE.md) and read the output.
