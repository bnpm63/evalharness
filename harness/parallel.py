"""Running many attempts at once: a job queue and a worker pool.

    plan_jobs()   decide WHAT to run: one Job per (task, attempt), each with its run_id
    run_batch()   decide HOW to run it: N worker threads pulling Jobs off a queue

Separating the two is the point of having a queue. Planning is instant and writes a
manifest to disk before any work starts; running is slow, parallel, and can be interrupted
and resumed against that manifest.

CONCURRENCY VS PARALLELISM
    Concurrency is *managing* several things in progress at once. Parallelism is
    *executing* several things at the same instant on different cores. These workers are
    threads, and Python's GIL means only one thread runs Python bytecode at a time -- so
    the threads are concurrent, not parallel. That is fine, because a worker spends almost
    all its time *waiting*: on `docker exec`, on pytest in a subprocess, on the API. A
    waiting thread releases the GIL. The real parallel work happens in the containers and
    subprocesses, which are separate OS processes on separate cores.

    The alternative was multiprocessing, which gives true parallelism for Python code. It
    would buy nothing here -- there is no heavy Python computation to parallelise -- and it
    costs process start-up, pickling every Job and result across a process boundary, and
    harder debugging. Threads are the right tool for I/O-bound waiting. A distributed
    queue (Redis, Celery) would be the right tool if workers lived on different machines;
    they don't.

WHY THE POOL IS FIXED-SIZE
    `--workers 4` means at most four attempts in flight, so at most four containers and
    4 x 512 MB of RAM. Without a cap, 200 queued attempts would be 200 containers and the
    machine would fall over. The queue is where work waits; the pool size is the throttle.
"""

from __future__ import annotations

import dataclasses
import json
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from harness.agents import build_agent
from harness.results import HARNESS_ERROR, PASSED, RunResult
from harness.runner import DEFAULT_RUNS_ROOT, run_attempt
from harness.tasks import load_task

BATCHES_DIRNAME = "batches"

# The sentinel a worker receives when it should exit. A unique object rather than None so
# no legitimate queue item can ever be mistaken for it.
_STOP = object()


@dataclass(frozen=True)
class Job:
    """One unit of work: attempt number `attempt` of `task` by the agent named `agent_spec`.

    The run_id is minted HERE, when the job is planned, before any work happens. That is
    what makes everything downstream idempotent: a retry reuses the same run_id, so it
    overwrites the same `runs/<run_id>/result.json` instead of adding a second one. The
    batch can never contain more results than it planned jobs.

    The agent is a spec string, not an Agent object, so each attempt builds a fresh one.
    Sharing one agent object between threads would make any state it keeps -- a counter, a
    cache, a connection -- a race condition waiting to happen.
    """

    run_id: str
    task: object        # a harness.tasks.Task
    agent_spec: str
    attempt: int


@dataclass
class BatchConfig:
    """Everything about HOW to run a batch, separate from WHAT to run."""

    workers: int = 2
    sandbox_kind: str = "local"
    runs_root: Path = DEFAULT_RUNS_ROOT
    max_retries: int = 2
    retry_backoff_seconds: float = 2.0
    limits: object = None
    timeout_seconds: int = None        # caps every task's own timeout_seconds
    max_cost_usd: float = None         # per-run tripwire, passed to the agent
    budget_usd: float = None           # stop taking new jobs once this much is spent
    # Injected so tests can supply agents that fail on purpose. In normal use this is just
    # build_agent; the parallel machinery never needs to know which agents exist.
    agent_factory: object = build_agent


@dataclass
class BatchOutcome:
    batch_id: str
    results: dict = field(default_factory=dict)     # run_id -> final RunResult
    skipped: list = field(default_factory=list)     # run_ids not run (stopped, or resumed)
    stopped_reason: str = None
    spent_usd: float = 0.0
    wall_seconds: float = 0.0


# --------------------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------------------

def plan_jobs(tasks, agent_spec, attempts=1) -> list:
    """One Job per (task, attempt), each with a freshly minted run_id."""
    return [
        Job(run_id=uuid.uuid4().hex, task=task, agent_spec=agent_spec, attempt=attempt)
        for task in tasks
        for attempt in range(1, attempts + 1)
    ]


def write_manifest(batch_id, jobs, config, runs_root) -> Path:
    """Record the plan on disk before any work starts.

    If the process dies -- Ctrl-C, kill -9, a laptop lid -- the manifest still says
    exactly which run_ids this batch meant to produce. Comparing it against which
    `result.json` files exist is how a batch resumes without redoing finished work or
    double-counting anything.
    """
    path = Path(runs_root) / BATCHES_DIRNAME / "{}.json".format(batch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "batch_id": batch_id,
        "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "sandbox": config.sandbox_kind,
        "jobs": [
            {"run_id": job.run_id, "task_id": job.task.id, "task_path": str(job.task.path),
             "agent_spec": job.agent_spec, "attempt": job.attempt}
            for job in jobs
        ],
    }
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return path


def load_manifest(batch_id, runs_root) -> tuple:
    """Rebuild a batch's Jobs from its manifest. Returns (jobs, manifest dict)."""
    path = Path(runs_root) / BATCHES_DIRNAME / "{}.json".format(batch_id)
    if not path.is_file():
        raise FileNotFoundError("no batch manifest at {}".format(path))
    manifest = json.loads(path.read_text(encoding="utf-8"))
    tasks = {}
    jobs = []
    for entry in manifest["jobs"]:
        task_path = entry["task_path"]
        if task_path not in tasks:
            tasks[task_path] = load_task(task_path)
        jobs.append(Job(run_id=entry["run_id"], task=tasks[task_path],
                        agent_spec=entry["agent_spec"], attempt=entry["attempt"]))
    return jobs, manifest


def finished_run_ids(jobs, runs_root) -> set:
    """run_ids that already have a final result on disk.

    "Final" means anything except HARNESS_ERROR. A harness error is not a measurement --
    it says my infrastructure broke -- so on resume it gets another chance.
    """
    done = set()
    for job in jobs:
        result_file = Path(runs_root) / job.run_id / "result.json"
        if not result_file.is_file():
            continue
        try:
            status = json.loads(result_file.read_text(encoding="utf-8")).get("status")
        except ValueError:
            continue   # a half-written file from a hard kill: treat as not done
        if status != HARNESS_ERROR:
            done.add(job.run_id)
    return done


# --------------------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------------------

def run_batch(jobs, config=None, batch_id=None, on_result=None, skip_run_ids=()) -> BatchOutcome:
    """Run every Job on a pool of `config.workers` threads and return the final results.

    `on_result(result)` is called once per job, with its final result, from whichever
    worker finished it -- so it must be thread-safe. The CLI uses it to print progress.
    """
    config = config or BatchConfig()
    batch_id = batch_id or uuid.uuid4().hex[:12]
    outcome = BatchOutcome(batch_id=batch_id)
    started = time.monotonic()

    skip = set(skip_run_ids)
    pending = [job for job in jobs if job.run_id not in skip]
    outcome.skipped.extend(job.run_id for job in jobs if job.run_id in skip)

    # One lock guards everything the workers share: the results dict, the running cost
    # and the callback. Holding a lock only around these few lines -- never around the
    # slow run_attempt call -- is what keeps the workers actually concurrent.
    lock = threading.Lock()
    stop = threading.Event()
    work = queue.Queue()

    for job in pending:
        work.put((job, 0))   # (job, how many times it has been retried so far)

    def record_final(result):
        with lock:
            # Keyed by run_id, so even if something did deliver the same run twice, the
            # batch would hold one result for it. Idempotent in memory as well as on disk.
            outcome.results[result.run_id] = result
            outcome.spent_usd += result.cost_usd or 0.0
            if config.budget_usd is not None and outcome.spent_usd >= config.budget_usd:
                if not stop.is_set():
                    outcome.stopped_reason = "budget of ${:.2f} reached".format(config.budget_usd)
                stop.set()
            if on_result:
                on_result(result)

    def worker():
        while True:
            item = work.get()
            if item is _STOP:
                work.task_done()
                return
            job, retries = item
            try:
                if stop.is_set():
                    # Draining: leave the job unrun. It has no result.json, so a resume
                    # will pick it up. Recording a fake failure here would be a lie.
                    with lock:
                        outcome.skipped.append(job.run_id)
                    continue

                result = _attempt(job, retries, config, batch_id)

                if result.retryable and retries < config.max_retries and not stop.is_set():
                    # Back on the queue with the SAME run_id. Note the order: put() before
                    # task_done() (in the finally below). put() raises the queue's count
                    # of unfinished items before task_done() lowers it, so the queue can
                    # never look empty -- and the batch can never finish -- while a retry
                    # is in flight.
                    if config.retry_backoff_seconds:
                        time.sleep(config.retry_backoff_seconds * (2 ** retries))
                    work.put((job, retries + 1))
                else:
                    record_final(result)
            finally:
                work.task_done()

    threads = [
        threading.Thread(target=worker, name="harness-worker-{}".format(i), daemon=True)
        for i in range(max(1, config.workers))
    ]
    for thread in threads:
        thread.start()

    try:
        # Not work.join(): that blocks in a way Ctrl-C cannot interrupt cleanly. Polling
        # keeps the main thread responsive so a KeyboardInterrupt lands here.
        while work.unfinished_tasks:
            time.sleep(0.05)
    except KeyboardInterrupt:
        # Graceful shutdown. Workers stop taking new jobs, finish the attempt they are on,
        # and their finally blocks remove their containers. Unstarted jobs stay unrun and
        # the manifest lets a resume finish them.
        outcome.stopped_reason = "interrupted"
        stop.set()
        while work.unfinished_tasks:
            time.sleep(0.05)
    finally:
        for _ in threads:
            work.put(_STOP)
        for thread in threads:
            thread.join(timeout=30)

    outcome.wall_seconds = round(time.monotonic() - started, 3)
    return outcome


def _attempt(job, retries, config, batch_id) -> RunResult:
    """Run one job. Never raises: a worker that dies takes its queue slot with it.

    run_attempt already turns agent crashes into AGENT_ERROR. This catches the remaining
    case -- a bug in the harness itself, or building the agent failing -- and turns it
    into HARNESS_ERROR with a written result, rather than letting the thread die. A dead
    thread would leave its job counted as unfinished forever, and the batch would hang.
    """
    task = job.task
    if config.timeout_seconds:
        # Task is frozen, so this makes a modified copy rather than mutating the shared one
        # that other workers are reading.
        task = dataclasses.replace(task, timeout_seconds=min(task.timeout_seconds, config.timeout_seconds))
    try:
        agent = config.agent_factory(job.agent_spec, task=task)
        if config.max_cost_usd is not None and hasattr(agent, "max_cost_usd"):
            agent.max_cost_usd = config.max_cost_usd
        return run_attempt(
            task, agent,
            sandbox_kind=config.sandbox_kind, runs_root=config.runs_root,
            attempt=job.attempt, run_id=job.run_id, limits=config.limits,
            batch_id=batch_id, retries=retries,
        )
    except Exception as exc:
        result = RunResult(
            run_id=job.run_id, task_id=job.task.id, agent_name=job.agent_spec,
            status=HARNESS_ERROR, attempt=job.attempt, sandbox=config.sandbox_kind,
            batch_id=batch_id, retries=retries,
            error="worker crashed: {}: {}".format(type(exc).__name__, exc),
        )
        if config.runs_root is not None:
            result.write(config.runs_root)
        return result


# --------------------------------------------------------------------------------------
# Summarising
# --------------------------------------------------------------------------------------

def summarize(results) -> dict:
    """Pass rates per task and overall.

    The rule that matters: HARNESS_ERROR results are NOT in the denominator. They are not
    measurements of the agent -- they say my infrastructure broke -- so counting them as
    failures would let my bugs lower the agent's score. They are reported separately so
    they cannot be hidden either.
    """
    per_task = {}
    for result in results:
        row = per_task.setdefault(result.task_id, {
            "attempts": 0, "measured": 0, "passed": 0, "harness_errors": 0, "statuses": {},
        })
        row["attempts"] += 1
        row["statuses"][result.status] = row["statuses"].get(result.status, 0) + 1
        if result.status == HARNESS_ERROR:
            row["harness_errors"] += 1
            continue
        row["measured"] += 1
        if result.passed:
            row["passed"] += 1

    for row in per_task.values():
        row["pass_rate"] = (row["passed"] / row["measured"]) if row["measured"] else None

    measured = sum(r["measured"] for r in per_task.values())
    passed = sum(r["passed"] for r in per_task.values())
    return {
        "tasks": dict(sorted(per_task.items())),
        "measured": measured,
        "passed": passed,
        "harness_errors": sum(r["harness_errors"] for r in per_task.values()),
        "pass_rate": (passed / measured) if measured else None,
    }
