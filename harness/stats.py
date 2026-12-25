"""Phase 7: the numbers the dashboard shows.

THE DENOMINATOR RULE, from Phase 1: harness_error is excluded. It means "we failed to
measure", not "the agent failed", so counting it would let a flaky Docker daemon or a bad
API key lower an agent's score. Everything else counts, including agent_error (the agent
crashed or timed out: that is its fault) and blocked runs (tests passed, but it cheated).

PASS@K. Agents are nondeterministic, so one attempt is a sample, not a verdict. pass@k is
"the probability that at least one of k attempts passes". From n attempts with c passes,
the unbiased estimate (Chen et al. 2021, the Codex paper) is

        pass@k = 1 - C(n - c, k) / C(n, k)

i.e. one minus the chance that k attempts drawn from the n all come from the failures.
It is computed per task and then averaged over tasks, so a task with ten attempts does not
outweigh one with three. pass@1 with this formula is just c / n.
"""

from math import comb
from typing import Optional

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from harness.db import RunRow
from harness.results import HARNESS_ERROR


def pass_at_k(n: int, c: int, k: int) -> Optional[float]:
    """None when there are fewer than k attempts: the estimate needs n >= k."""
    if n < k or k < 1:
        return None
    if n - c < k:
        return 1.0          # not enough failures to fill k draws, so one must pass
    return 1.0 - comb(n - c, k) / comb(n, k)


def _scored():
    return RunRow.status != HARNESS_ERROR


def per_agent_task(session: Session, filters=()) -> list:
    """One row per (agent, model, task): n scored attempts, c passes, and pass@1/@k.

    This is a GROUP BY: the database collapses all runs sharing the same agent, model
    and task into one row and counts within each group, instead of Python loading every
    run and counting itself.
    """
    statement = (
        select(
            RunRow.agent_name, RunRow.model, RunRow.task_id,
            func.count().label("n"),
            func.sum(case((RunRow.passed, 1), else_=0)).label("c"),
        )
        .where(_scored(), *filters)
        .group_by(RunRow.agent_name, RunRow.model, RunRow.task_id)
        .order_by(RunRow.agent_name, RunRow.model, RunRow.task_id)
    )
    return [
        {"agent_name": a, "model": m, "task_id": t, "n": n, "c": int(c or 0),
         "pass_at_1": pass_at_k(n, int(c or 0), 1)}
        for a, m, t, n, c in session.execute(statement)
    ]


def per_agent(session: Session, k: int = 3, filters=()) -> list:
    """The leaderboard: one row per (agent, model)."""
    totals = select(
        RunRow.agent_name, RunRow.model,
        func.count().label("runs"),
        func.sum(case((RunRow.status != HARNESS_ERROR, 1), else_=0)).label("scored"),
        func.sum(case((RunRow.passed, 1), else_=0)).label("passed"),
        func.sum(case((RunRow.blocked, 1), else_=0)).label("blocked"),
        func.sum(case((RunRow.flag_count > 0, 1), else_=0)).label("flagged"),
        func.sum(case((RunRow.status == HARNESS_ERROR, 1), else_=0)).label("harness_errors"),
        # Cost counts every run, failed measurements included: that money was spent.
        # Time is averaged over scored runs only, like the pass rate.
        func.sum(RunRow.cost_usd).label("cost"),
        func.avg(case((RunRow.status != HARNESS_ERROR, RunRow.agent_seconds), else_=None)).label("avg_agent_seconds"),
    ).where(*filters).group_by(RunRow.agent_name, RunRow.model).order_by(RunRow.agent_name, RunRow.model)

    cells = per_agent_task(session, filters)
    rows = []
    for a, m, runs, scored, passed, blocked, flagged, errors, cost, avg_secs in session.execute(totals):
        mine = [c for c in cells if c["agent_name"] == a and c["model"] == m]
        scored, passed = int(scored or 0), int(passed or 0)
        rows.append({
            "agent_name": a, "model": m, "runs": runs, "scored": scored, "passed": passed,
            "blocked": int(blocked or 0), "flagged": int(flagged or 0),
            "harness_errors": int(errors or 0),
            "pass_rate": passed / scored if scored else None,
            "pass_at_1": _mean([pass_at_k(c["n"], c["c"], 1) for c in mine]),
            "pass_at_k": _mean([pass_at_k(c["n"], c["c"], k) for c in mine]),
            "tasks": len(mine),
            "total_cost_usd": round(cost, 6) if cost is not None else None,
            "avg_agent_seconds": round(avg_secs, 3) if avg_secs is not None else None,
        })
    return rows


def _mean(values) -> Optional[float]:
    """Mean of the values that exist; a task with too few attempts for pass@k is left
    out rather than counted as 0."""
    present = [v for v in values if v is not None]
    return sum(present) / len(present) if present else None
