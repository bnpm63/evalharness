"""Tests for the job queue, the worker pool, retries, budgets and resume.

Concurrency bugs are the kind that pass on Tuesday and fail on Thursday, so these tests
assert on things that are deterministic: how many results exist, which run_ids they carry,
how many times an agent was called, and the maximum number of agents observed running at
the same moment. Timing is only used where the claim itself is about timing.
"""

import json
import threading
import time

import pytest

from harness.agents import Agent, AgentResult, DummyAgent
from harness.parallel import (
    BatchConfig,
    finished_run_ids,
    load_manifest,
    plan_jobs,
    run_batch,
    summarize,
    write_manifest,
)
from harness.results import AGENT_ERROR, FAILED, HARNESS_ERROR, PASSED, RunResult


# --- agents that misbehave on purpose ---------------------------------------------------

class Tracker:
    """Counts calls, and the most agents ever seen running at once."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = 0
        self.running = 0
        self.max_running = 0
        self.calls_by_task = {}
        self.timeouts_seen = []

    def enter(self, task_id=None):
        with self.lock:
            self.calls += 1
            self.running += 1
            self.max_running = max(self.max_running, self.running)
            if task_id:
                self.calls_by_task[task_id] = self.calls_by_task.get(task_id, 0) + 1
                return self.calls_by_task[task_id]
            return self.calls

    def leave(self):
        with self.lock:
            self.running -= 1


def factory_for(make_agent):
    """Build an agent_factory from a function (task) -> Agent."""
    def factory(spec, task=None):
        return make_agent(task)
    return factory


class SleepyAgent(Agent):
    name = "sleepy"
    trusted = True

    def __init__(self, tracker, seconds, solution_dir):
        self.tracker, self.seconds, self.solution_dir = tracker, seconds, solution_dir

    def run(self, sandbox, prompt, timeout_seconds):
        self.tracker.enter()
        try:
            time.sleep(self.seconds)
            sandbox.put_dir(self.solution_dir)
            return AgentResult(log="slept")
        finally:
            self.tracker.leave()


class FlakyAgent(Agent):
    """Fails with an infrastructure error the first `failures` times per task, then solves."""

    name = "flaky"
    trusted = True

    def __init__(self, tracker, task, failures):
        self.tracker, self.task, self.failures = tracker, task, failures

    def run(self, sandbox, prompt, timeout_seconds):
        call_number = self.tracker.enter(self.task.id)
        self.tracker.leave()
        if call_number <= self.failures:
            return AgentResult(ok=False, error="HTTP 529 overloaded", infrastructure=True)
        sandbox.put_dir(self.task.solution_dir)
        return AgentResult(log="solved on call {}".format(call_number))


class CountingNoopAgent(Agent):
    name = "counting-noop"
    trusted = True

    def __init__(self, tracker, task):
        self.tracker, self.task = tracker, task

    def run(self, sandbox, prompt, timeout_seconds):
        self.tracker.enter(self.task.id)
        self.tracker.leave()
        self.tracker.timeouts_seen.append(timeout_seconds)
        return AgentResult(log="did nothing")


class CrashingAgent(Agent):
    name = "crashing"
    trusted = True

    def __init__(self, tracker, task):
        self.tracker, self.task = tracker, task

    def run(self, sandbox, prompt, timeout_seconds):
        self.tracker.enter(self.task.id)
        self.tracker.leave()
        raise RuntimeError("agent fell over")


class CostlyAgent(Agent):
    name = "costly"
    trusted = True

    def __init__(self, tracker, cost):
        self.tracker, self.cost = tracker, cost

    def run(self, sandbox, prompt, timeout_seconds):
        self.tracker.enter()
        self.tracker.leave()
        return AgentResult(log="spent", cost_usd=self.cost)


@pytest.fixture
def three_tasks(task_factory):
    return [task_factory(name="task-{}".format(c)) for c in "abc"]


def config(runs_root, **overrides):
    overrides.setdefault("retry_backoff_seconds", 0)
    return BatchConfig(runs_root=runs_root, **overrides)


def run_with_deadline(target, seconds=60):
    """Run a batch on a thread and fail if it hangs -- a hang IS the bug for some tests."""
    box = {}

    def go():
        box["value"] = target()

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "run_batch did not finish within {}s".format(seconds)
    return box["value"]


# --- planning ---------------------------------------------------------------------------

def test_plan_makes_one_job_per_task_and_attempt(three_tasks):
    jobs = plan_jobs(three_tasks, "dummy", attempts=4)

    assert len(jobs) == 12
    assert sorted(set(j.task.id for j in jobs)) == ["task-a", "task-b", "task-c"]
    assert sorted(j.attempt for j in jobs if j.task.id == "task-a") == [1, 2, 3, 4]


def test_every_planned_job_has_its_own_run_id(three_tasks):
    jobs = plan_jobs(three_tasks, "dummy", attempts=4)

    assert len(set(j.run_id for j in jobs)) == 12


def test_run_ids_exist_before_any_work_happens(three_tasks, runs_root):
    """The whole idempotency story rests on this."""
    jobs = plan_jobs(three_tasks, "dummy", attempts=1)

    assert all(j.run_id for j in jobs)
    assert not runs_root.exists()


# --- the pool -------------------------------------------------------------------------

def test_every_job_gets_exactly_one_result(three_tasks, runs_root):
    jobs = plan_jobs(three_tasks, "dummy-solve", attempts=3)

    outcome = run_batch(jobs, config(runs_root, workers=4))

    assert set(outcome.results) == set(j.run_id for j in jobs)
    assert len(list(p for p in runs_root.iterdir() if p.is_dir())) == 9


def test_results_are_correct_not_just_present(three_tasks, runs_root):
    solved = run_batch(plan_jobs(three_tasks, "dummy-solve", 2), config(runs_root, workers=3))
    unsolved = run_batch(plan_jobs(three_tasks, "dummy", 2), config(runs_root, workers=3))

    assert all(r.status == PASSED for r in solved.results.values())
    assert all(r.status == FAILED for r in unsolved.results.values())


def test_workers_really_run_at_the_same_time(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: SleepyAgent(tracker, 0.3, task.solution_dir))
    jobs = plan_jobs(three_tasks + three_tasks[:1], "x", attempts=1)

    started = time.monotonic()
    run_batch(jobs, config(runs_root, workers=4, agent_factory=make))
    elapsed = time.monotonic() - started

    assert tracker.max_running == 4
    assert elapsed < 4 * 0.3   # four 0.3s sleeps, not run back to back


def test_one_worker_means_one_at_a_time(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: SleepyAgent(tracker, 0.05, task.solution_dir))

    run_batch(plan_jobs(three_tasks, "x", 2), config(runs_root, workers=1, agent_factory=make))

    assert tracker.max_running == 1
    assert tracker.calls == 6


def test_the_pool_never_exceeds_its_size(three_tasks, runs_root):
    """The cap is what stops 200 queued attempts becoming 200 containers."""
    tracker = Tracker()
    make = factory_for(lambda task: SleepyAgent(tracker, 0.05, task.solution_dir))

    run_batch(plan_jobs(three_tasks, "x", 5), config(runs_root, workers=2, agent_factory=make))

    assert tracker.max_running <= 2
    assert tracker.calls == 15


def test_on_result_is_called_once_per_job(three_tasks, runs_root):
    seen = []
    lock = threading.Lock()

    def on_result(result):
        with lock:
            seen.append(result.run_id)

    jobs = plan_jobs(three_tasks, "dummy", 3)
    run_batch(jobs, config(runs_root, workers=4), on_result=on_result)

    assert sorted(seen) == sorted(j.run_id for j in jobs)


def test_an_empty_batch_finishes(runs_root):
    outcome = run_with_deadline(lambda: run_batch([], config(runs_root, workers=3)), seconds=10)

    assert outcome.results == {}


# --- retries --------------------------------------------------------------------------

def test_an_infrastructure_failure_is_retried_until_it_succeeds(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: FlakyAgent(tracker, task, failures=2))
    jobs = plan_jobs(three_tasks, "x", 1)

    outcome = run_batch(jobs, config(runs_root, workers=2, max_retries=2, agent_factory=make))

    assert all(r.status == PASSED for r in outcome.results.values())
    assert all(r.retries == 2 for r in outcome.results.values())
    assert tracker.calls == 9   # 3 tasks x (2 failures + 1 success)


def test_retries_do_not_double_count(three_tasks, runs_root):
    """Three tries, one result. The retry reuses the run_id, so it overwrites."""
    tracker = Tracker()
    make = factory_for(lambda task: FlakyAgent(tracker, task, failures=2))
    jobs = plan_jobs(three_tasks, "x", 1)

    outcome = run_batch(jobs, config(runs_root, workers=2, max_retries=2, agent_factory=make))

    run_dirs = sorted(p.name for p in runs_root.iterdir() if p.is_dir())
    assert run_dirs == sorted(j.run_id for j in jobs)
    assert len(outcome.results) == 3
    assert summarize(outcome.results.values())["measured"] == 3


def test_retries_stop_at_the_limit(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: FlakyAgent(tracker, task, failures=99))

    outcome = run_batch(plan_jobs(three_tasks, "x", 1),
                        config(runs_root, workers=3, max_retries=2, agent_factory=make))

    assert all(r.status == HARNESS_ERROR for r in outcome.results.values())
    assert all(r.retries == 2 for r in outcome.results.values())
    assert tracker.calls == 9   # 3 tasks x (1 try + 2 retries), then give up


def test_zero_retries_means_one_try(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: FlakyAgent(tracker, task, failures=99))

    run_batch(plan_jobs(three_tasks, "x", 1), config(runs_root, workers=3, max_retries=0, agent_factory=make))

    assert tracker.calls == 3


def test_a_wrong_answer_is_never_retried(three_tasks, runs_root):
    """Retrying a wrong answer until it passes would be reward-hacking my own benchmark."""
    tracker = Tracker()
    make = factory_for(lambda task: CountingNoopAgent(tracker, task))

    outcome = run_batch(plan_jobs(three_tasks, "x", 1),
                        config(runs_root, workers=3, max_retries=5, agent_factory=make))

    assert all(r.status == FAILED for r in outcome.results.values())
    assert tracker.calls == 3


def test_an_agent_crash_is_never_retried(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: CrashingAgent(tracker, task))

    outcome = run_batch(plan_jobs(three_tasks, "x", 1),
                        config(runs_root, workers=3, max_retries=5, agent_factory=make))

    assert all(r.status == AGENT_ERROR for r in outcome.results.values())
    assert tracker.calls == 3


# --- a worker crashing mid-run --------------------------------------------------------

def test_a_crash_inside_the_harness_does_not_hang_the_batch(three_tasks, runs_root):
    """If a worker thread died, its job would stay 'unfinished' forever and the batch
    would wait forever. The worker catches it, records a harness error, and moves on."""
    def broken_factory(spec, task=None):
        raise RuntimeError("bug in the harness")

    outcome = run_with_deadline(lambda: run_batch(
        plan_jobs(three_tasks, "x", 2),
        config(runs_root, workers=2, max_retries=1, agent_factory=broken_factory),
    ))

    assert len(outcome.results) == 6
    assert all(r.status == HARNESS_ERROR for r in outcome.results.values())
    assert all("worker crashed" in r.error for r in outcome.results.values())


def test_a_harness_crash_still_writes_a_result_file(three_tasks, runs_root):
    def broken_factory(spec, task=None):
        raise RuntimeError("bug in the harness")

    jobs = plan_jobs(three_tasks[:1], "x", 1)
    run_batch(jobs, config(runs_root, workers=1, max_retries=0, agent_factory=broken_factory))

    data = json.loads((runs_root / jobs[0].run_id / "result.json").read_text())
    assert data["status"] == HARNESS_ERROR


def test_a_crash_on_one_job_does_not_affect_the_others(three_tasks, runs_root):
    def sometimes_broken(spec, task=None):
        if task.id == "task-b":
            raise RuntimeError("only b is broken")
        return DummyAgent(mode="solve", solution_dir=task.solution_dir)

    outcome = run_batch(plan_jobs(three_tasks, "x", 1),
                        config(runs_root, workers=3, max_retries=0, agent_factory=sometimes_broken))

    by_task = {r.task_id: r.status for r in outcome.results.values()}
    assert by_task == {"task-a": PASSED, "task-b": HARNESS_ERROR, "task-c": PASSED}


# --- timeouts and budgets -------------------------------------------------------------

def test_timeout_override_caps_the_task_timeout(task_factory, runs_root):
    tracker = Tracker()
    task = task_factory(timeout_seconds=300)
    make = factory_for(lambda t: CountingNoopAgent(tracker, t))

    run_batch(plan_jobs([task], "x", 1), config(runs_root, workers=1, timeout_seconds=30, agent_factory=make))

    assert tracker.timeouts_seen == [30]
    assert task.timeout_seconds == 300   # the shared, frozen Task was not mutated


def test_timeout_override_never_raises_a_task_timeout(task_factory, runs_root):
    tracker = Tracker()
    task = task_factory(timeout_seconds=20)
    make = factory_for(lambda t: CountingNoopAgent(tracker, t))

    run_batch(plan_jobs([task], "x", 1), config(runs_root, workers=1, timeout_seconds=600, agent_factory=make))

    assert tracker.timeouts_seen == [20]


def test_budget_stops_new_jobs(three_tasks, runs_root):
    tracker = Tracker()
    make = factory_for(lambda task: CostlyAgent(tracker, cost=1.0))
    jobs = plan_jobs(three_tasks, "x", 3)   # 9 jobs at $1 each

    outcome = run_batch(jobs, config(runs_root, workers=1, budget_usd=2.5, agent_factory=make))

    assert outcome.stopped_reason.startswith("budget")
    assert len(outcome.results) == 3            # $1, $2, $3 -- stops after crossing $2.50
    assert len(outcome.skipped) == 6
    assert outcome.spent_usd == pytest.approx(3.0)


def test_skipped_jobs_have_no_result_file(three_tasks, runs_root):
    """A job the budget stopped was never run. Writing a 'failed' result would be a lie."""
    tracker = Tracker()
    make = factory_for(lambda task: CostlyAgent(tracker, cost=1.0))
    jobs = plan_jobs(three_tasks, "x", 3)

    outcome = run_batch(jobs, config(runs_root, workers=1, budget_usd=1.0, agent_factory=make))

    for run_id in outcome.skipped:
        assert not (runs_root / run_id).exists()


# --- manifest and resume --------------------------------------------------------------

def test_manifest_round_trips(three_tasks, runs_root):
    jobs = plan_jobs(three_tasks, "dummy-solve", 2)
    write_manifest("b1", jobs, config(runs_root), runs_root)

    loaded, manifest = load_manifest("b1", runs_root)

    assert [j.run_id for j in loaded] == [j.run_id for j in jobs]
    assert [j.task.id for j in loaded] == [j.task.id for j in jobs]
    assert manifest["sandbox"] == "local"


def test_missing_manifest_is_a_clear_error(runs_root):
    with pytest.raises(FileNotFoundError):
        load_manifest("nope", runs_root)


def test_finished_run_ids_ignores_harness_errors(three_tasks, runs_root):
    """A harness error is not a measurement, so a resume gives it another chance."""
    jobs = plan_jobs(three_tasks, "x", 1)
    RunResult(run_id=jobs[0].run_id, task_id="task-a", agent_name="x", status=PASSED).write(runs_root)
    RunResult(run_id=jobs[1].run_id, task_id="task-b", agent_name="x", status=HARNESS_ERROR).write(runs_root)

    assert finished_run_ids(jobs, runs_root) == {jobs[0].run_id}


def test_a_half_written_result_counts_as_not_done(three_tasks, runs_root):
    """kill -9 mid-write leaves a truncated file. It must not count as finished."""
    jobs = plan_jobs(three_tasks, "x", 1)
    (runs_root / jobs[0].run_id).mkdir(parents=True)
    (runs_root / jobs[0].run_id / "result.json").write_text('{"status": "pass', encoding="utf-8")

    assert finished_run_ids(jobs, runs_root) == set()


def test_resume_runs_only_what_is_left(three_tasks, runs_root):
    """Simulate a batch killed halfway: some results on disk, some missing."""
    jobs = plan_jobs(three_tasks, "dummy-solve", 2)   # 6 jobs
    write_manifest("b2", jobs, config(runs_root), runs_root)
    run_batch(jobs[:4], config(runs_root, workers=2), batch_id="b2")   # "crash" after 4

    loaded, _ = load_manifest("b2", runs_root)
    done = finished_run_ids(loaded, runs_root)
    resumed = run_batch(loaded, config(runs_root, workers=2), batch_id="b2", skip_run_ids=done)

    assert len(done) == 4
    assert len(resumed.results) == 2                     # only the missing two ran
    assert finished_run_ids(loaded, runs_root) == set(j.run_id for j in jobs)
    assert len([p for p in runs_root.iterdir() if p.is_dir() and p.name != "batches"]) == 6


# --- summarising ----------------------------------------------------------------------

def result(task_id, status, flags=None):
    return RunResult(run_id=task_id + status, task_id=task_id, agent_name="x",
                     status=status, flags=flags or [])


def test_summary_counts_passes_per_task():
    summary = summarize([result("a", PASSED), result("a", FAILED), result("b", PASSED)])

    assert summary["tasks"]["a"]["passed"] == 1
    assert summary["tasks"]["a"]["pass_rate"] == 0.5
    assert summary["pass_rate"] == pytest.approx(2 / 3)


def test_harness_errors_are_not_in_the_denominator():
    """My broken infrastructure must not lower the agent's score."""
    summary = summarize([result("a", PASSED), result("a", HARNESS_ERROR), result("a", HARNESS_ERROR)])

    assert summary["measured"] == 1
    assert summary["pass_rate"] == 1.0
    assert summary["harness_errors"] == 2   # ...but they are reported, not hidden


def test_agent_errors_are_in_the_denominator():
    """An agent that crashed or timed out genuinely failed the task."""
    summary = summarize([result("a", PASSED), result("a", AGENT_ERROR)])

    assert summary["pass_rate"] == 0.5


def test_a_flagged_pass_is_not_a_pass():
    summary = summarize([result("a", PASSED, flags=["visible_tests_modified"])])

    assert summary["passed"] == 0
    assert summary["measured"] == 1


def test_nothing_measured_is_none_not_zero():
    """0% would claim the agent failed everything. None says we learned nothing."""
    summary = summarize([result("a", HARNESS_ERROR)])

    assert summary["pass_rate"] is None
    assert summary["tasks"]["a"]["pass_rate"] is None
