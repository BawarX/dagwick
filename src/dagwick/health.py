from __future__ import annotations

import logging
import math
import statistics
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

WINDOW_DAYS = 30
RECENT_DAYS = 7
MAX_RUNS = 500
MIN_RUNS_FOR_TREND = 3
TYPICAL_RUNS = 20  # the last successful runs that make "a typical run" for the checks
FINISHED = ("success", "failed")
STRIP_RUNS = 90  # squares in the run strip: three a day over the window, newest kept

# Verdict rules (see ``verdict``).
MIN_RUNS_FOR_VERDICT = 3
BROKEN_STREAK = 2  # this many failed runs in a row, newest first, is "broken"
STALE_FACTOR = 2  # no success for this many usual gaps between runs is "stale"
STALE_GRACE = timedelta(hours=1)  # ... and for at least one gap plus this long
FLAKY_MIN_FAILED = 2
FLAKY_MIN_PCT = 5  # failed runs as a share of finished runs
FLAKY_RETRY_PCT = 10  # tasks that needed a retry, when no run failed
SLOWER_PCT = 25  # matches the warning on the "Typical run" tile
RECOVERS_SHARE = 0.8

Run = tuple[str, datetime | None, datetime | None]

log = logging.getLogger(__name__)


def _state(value: Any) -> str:
    return str(getattr(value, "value", value))


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max((_utc(end) - _utc(start)).total_seconds(), 0.0)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def summarise(
    runs: Iterable[Run], tasks_finished: int, tasks_retried: int, now: datetime
) -> dict[str, Any]:
    runs = list(runs)
    succeeded = [r for r in runs if r[0] == "success"]
    failed = sum(1 for r in runs if r[0] == "failed")
    recent_since = now - timedelta(days=RECENT_DAYS)
    recent, earlier = [], []
    for _, start, end in succeeded:
        took = _seconds(start, end)
        if took is not None:
            (recent if _utc(end) >= recent_since else earlier).append(took)
    finished = len(succeeded) + failed
    trend = earlier_median = None
    if len(recent) >= MIN_RUNS_FOR_TREND and len(earlier) >= MIN_RUNS_FOR_TREND:
        before = statistics.median(earlier)
        if before > 0:
            trend = round((statistics.median(recent) - before) / before * 100)
            earlier_median = round(before, 1)
    last = runs[0] if runs else None
    return {
        "window_days": WINDOW_DAYS,
        "runs": finished,
        "succeeded": len(succeeded),
        "failed": failed,
        "success_rate": round(len(succeeded) / finished * 100, 1) if finished else None,
        "tasks_finished": tasks_finished,
        "tasks_retried": tasks_retried,
        "retry_rate": round(tasks_retried / tasks_finished * 100, 1) if tasks_finished else None,
        "median_seconds": _median(recent or earlier),
        "duration_trend_pct": trend,
        "earlier_median_seconds": earlier_median,
        "last_state": last[0] if last else None,
        "last_end": _utc(last[2]).isoformat() if last and last[2] else None,
        "truncated": len(runs) >= MAX_RUNS,
    }


def _js_round(value: float) -> int:
    """Round half up, like Math.round in the UI (Python's round goes to even)."""
    return math.floor(value + 0.5)


def duration_text(seconds: float) -> str:
    """Same wording as ``duration`` in the UI: 42 s, 12 min, 1 h 30 min."""
    if seconds < 60:
        return f"{_js_round(seconds)} s"
    if seconds < 3600:
        return f"{_js_round(seconds / 60)} min"
    hours, minutes = int(seconds // 3600), _js_round((seconds % 3600) / 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _ago(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{max(round(hours * 60), 0)} min ago"
    if hours < 48:
        return f"{round(hours)} h ago"
    return f"{round(hours / 24)} days ago"


def _every(seconds: float) -> str:
    """How often a DAG runs, from the usual gap between its runs."""
    hours = seconds / 3600
    if hours < 0.75:
        return f"every {max(round(seconds / 60), 1)} min"
    if hours < 1.5:
        return "hourly"
    if hours < 20:
        return f"every {round(hours)} h"
    if hours < 36:
        return "daily"
    if 5.5 * 24 <= hours < 9 * 24:
        return "weekly"
    return f"every {round(hours / 24)} days"


def _day(when: datetime) -> str:
    return f"{when.day} {when:%b}"


@dataclass(frozen=True)
class Freshness:
    """Is the data fresh? The input to the "Stale" verdict.

    Filled from the DAG's schedule by ``dagwick.freshness`` (#149, see
    ``freshness_input``). When that cannot be read, ``estimate_freshness`` guesses it
    from the gaps between runs and sets ``estimated``.
    """

    last_success: datetime | None
    expected_interval_seconds: float | None
    stale: bool
    missed_runs: int | None = None
    no_schedule_reason: str | None = None  # e.g. "manual": never stale
    is_paused: bool = False
    estimated: bool = False


def freshness_input(fresh: dict[str, Any] | None) -> Freshness | None:
    """The verdict's input from what ``dagwick.freshness.assess`` returns; None stays None."""
    if not fresh:
        return None
    last = fresh.get("last_success")
    return Freshness(
        last_success=datetime.fromisoformat(last) if isinstance(last, str) else last,
        expected_interval_seconds=fresh.get("expected_interval_seconds"),
        stale=bool(fresh.get("stale")),
        missed_runs=fresh.get("missed_runs"),
        no_schedule_reason=fresh.get("no_schedule_reason"),
        is_paused=bool(fresh.get("is_paused")),
    )


@dataclass(frozen=True)
class FailingTask:
    """A task that made runs fail in the window. The input to "Broken" and "Flaky".

    #148 (failing tasks with log links) is meant to fill this, log link included.
    Until it does, ``failing_tasks`` counts the first failed task of each failed run.
    """

    task_id: str
    failures: int  # failed runs this task failed in
    share: float  # failures / failed runs considered, 0..1
    latest_run_id: str | None = None
    log_url: str | None = None


def estimate_freshness(runs: Sequence[dict[str, Any]], now: datetime) -> Freshness:
    """Fallback when the schedule cannot be read: the median gap between run ends.

    Stale when there is no success for STALE_FACTOR gaps, and at least one gap plus
    STALE_GRACE, so a DAG that runs every few minutes isn't stale after a slow run.
    """
    ends = sorted(_utc(r["end"]) for r in runs if r["end"] is not None)
    gaps = [(b - a).total_seconds() for a, b in zip(ends, ends[1:], strict=False)]
    interval = statistics.median(gaps) if len(gaps) >= MIN_RUNS_FOR_VERDICT - 1 else None
    last_ok = next((_utc(r["end"]) for r in runs if r["state"] == "success" and r["end"]), None)
    if not interval or last_ok is None:
        return Freshness(last_ok, interval, stale=False, estimated=True)
    late = max(STALE_FACTOR * interval, interval + STALE_GRACE.total_seconds())
    since = (now - last_ok).total_seconds()
    return Freshness(
        last_ok,
        interval,
        stale=since > late,
        missed_runs=max(int(since // interval) - 1, 0),
        estimated=True,
    )


def failing_tasks(runs: Sequence[dict[str, Any]]) -> list[FailingTask]:
    """Stand-in for #148: the first failed task of each failed run, most failures first.

    ``runs`` are newest first; ``share`` counts failed runs with no known task too.
    """
    failed = [r for r in runs if r["state"] == "failed"]
    counts = Counter(r.get("failed_task") for r in failed if r.get("failed_task"))
    latest: dict[str, str] = {}
    for r in failed:
        latest.setdefault(r.get("failed_task") or "", r.get("run_id"))
    return [
        FailingTask(task, n, n / len(failed), latest_run_id=latest[task])
        for task, n in counts.most_common()
    ]


def _in_task(tasks: Sequence[FailingTask], almost: float = 0.8, mostly: float = 0.5) -> str:
    """Where runs fail: " in `x`" when one task explains it, "" when none stands out."""
    if not tasks:
        return ""
    top = max(tasks, key=lambda t: t.share)
    if top.share >= 1:
        return f" in `{top.task_id}`"
    if top.share >= almost:
        return f" almost always in `{top.task_id}`"
    if top.share >= mostly:
        return f" mostly in `{top.task_id}`"
    return ""


def verdict(
    runs: Sequence[dict[str, Any]],
    summary: dict[str, Any],
    now: datetime,
    freshness: Freshness | None = None,
    failing: Sequence[FailingTask] | None = None,
) -> dict[str, str]:
    """One sentence that says what the run health numbers mean.

    ``runs`` are the finished runs in the window, newest first, each with ``run_id``,
    ``state``, ``end`` and, optionally, ``failed_task``. ``summary`` is what
    ``summarise`` returns for the same runs. ``freshness`` comes from the schedule
    (#149, ``freshness_input``); without it, it is estimated from ``runs``. ``failing``
    (#148, for the whole window) defaults to a stand-in worked out from ``runs``.
    The first rule that matches wins: not enough runs, broken, stale, flaky, last run
    failed, getting slower, healthy. Task names are wrapped in backticks; the UI
    shows them as code.
    """
    finished = len(runs)
    if finished < MIN_RUNS_FOR_VERDICT:
        plural = "" if finished == 1 else "s"
        return {
            "kind": "not_enough",
            "label": "Not enough runs",
            "text": f"{finished} finished run{plural} in the last {WINDOW_DAYS} days; "
            f"a verdict needs at least {MIN_RUNS_FOR_VERDICT}.",
        }

    window_failing = failing_tasks(runs) if failing is None else list(failing)
    streak = next((i for i, r in enumerate(runs) if r["state"] != "failed"), finished)
    if streak >= BROKEN_STREAK:
        broken = runs[:streak]
        in_streak = failing_tasks(broken)
        if not in_streak:  # no task per run: the window's tasks that failed in the streak
            ids = {r["run_id"] for r in broken}
            in_streak = [t for t in window_failing if t.latest_run_id in ids]
        where = _in_task(in_streak)
        since = _utc(broken[-1]["end"])
        what = (
            f"all {streak} runs in the last {WINDOW_DAYS} days failed"
            if streak == finished
            else f"the last {streak} runs failed"
        )
        return {
            "kind": "broken",
            "label": f"Broken since {_day(since)}" if since else "Broken",
            "text": f"{what}{where}.",
        }

    fresh = estimate_freshness(runs, now) if freshness is None else freshness
    if fresh.stale and fresh.last_success and not fresh.no_schedule_reason:
        text = f"last success {_ago(now - _utc(fresh.last_success))}"
        if fresh.expected_interval_seconds:
            usually = "usually " if fresh.estimated else ""
            text += f"; it {usually}runs {_every(fresh.expected_interval_seconds)}"
        if fresh.is_paused:
            text += "; the DAG is paused"
        return {"kind": "stale", "label": "Stale", "text": f"{text}."}

    failed_at = [i for i, r in enumerate(runs) if r["state"] == "failed"]
    if len(failed_at) >= FLAKY_MIN_FAILED and len(failed_at) * 100 / finished >= FLAKY_MIN_PCT:
        one_in = round(finished / len(failed_at))
        rate = (
            f"fails about 1 run in {one_in}"
            if one_in >= 2
            else f"fails {len(failed_at)} of {finished} runs"
        )
        where = _in_task(window_failing)
        followed = [i for i in failed_at if i > 0]
        recovered = sum(1 for i in followed if runs[i - 1]["state"] == "success")
        recovers = bool(followed) and recovered / len(followed) >= RECOVERS_SHARE
        if where and recovers:
            text = f"{rate},{where}, and recovers on the next run."
        elif recovers:
            text = f"{rate} and recovers on the next run."
        else:
            text = f"{rate}{where}."
        return {"kind": "flaky", "label": "Flaky", "text": text}

    if streak == 1:
        where = _in_task(failing_tasks(runs[:1]))
        before = finished - 1
        ok = sum(1 for r in runs[1:] if r["state"] == "success")
        rest = (
            f"all {before} runs before it succeeded"
            if ok == before
            else f"{ok} of {before} runs before it succeeded"
        )
        return {"kind": "failed", "label": "Last run failed", "text": f"it failed{where}; {rest}."}

    retry = summary.get("retry_rate")
    if retry is not None and retry >= FLAKY_RETRY_PCT:
        return {
            "kind": "flaky",
            "label": "Flaky",
            "text": f"runs succeed, but {retry:g}% of tasks needed a retry to get there.",
        }

    now_s, before_s = summary.get("median_seconds"), summary.get("earlier_median_seconds")
    trend = summary.get("duration_trend_pct")
    if trend is not None and trend >= SLOWER_PCT and now_s and before_s:
        return {
            "kind": "slower",
            "label": "Getting slower",
            "text": f"about {duration_text(now_s)} now, up from {duration_text(before_s)} "
            f"before this week.",
        }

    succeeded = finished - len(failed_at)
    text = f"{succeeded} of {finished} runs succeeded"
    if now_s:
        pace = (
            "typically" if trend is None else "getting faster at" if trend <= -10 else "steady at"
        )
        text += f", {pace} about {duration_text(now_s)}"
    return {"kind": "healthy", "label": "Healthy", "text": f"{text}."}


def run_strip(runs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest STRIP_RUNS runs, oldest first, for the strip at the top of the panel."""
    return [
        {
            "run_id": r["run_id"],
            "state": r["state"],
            "end": _utc(r["end"]).isoformat() if r["end"] else None,
            "failed_task": r.get("failed_task"),
        }
        for r in reversed(runs[:STRIP_RUNS])
    ]


def describe(
    runs: Sequence[dict[str, Any]],
    tasks_finished: int,
    tasks_retried: int,
    now: datetime,
    fresh: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``summarise`` plus the verdict and the run strip, from runs newest first.

    Each run has ``run_id``, ``state``, ``start``, ``end`` and ``failed_task``.
    ``fresh`` is the DAG's freshness from ``dagwick.freshness`` (None when unknown).
    """
    summary = summarise(
        [(r["state"], r["start"], r["end"]) for r in runs], tasks_finished, tasks_retried, now
    )
    return {
        **summary,
        "verdict": verdict(runs, summary, now, freshness=freshness_input(fresh)),
        "strip": run_strip(runs),
    }


def median_seconds(
    runs: Iterable[tuple[str, datetime | None, datetime | None]],
) -> dict[str, float]:
    """dag_id -> median duration of the given ``(dag_id, start, end)`` runs, in seconds."""
    durations: dict[str, list[float]] = {}
    for dag_id, start, end in runs:
        took = _seconds(start, end)
        if took is not None:
            durations.setdefault(dag_id, []).append(took)
    return {dag_id: _median(values) for dag_id, values in durations.items()}


def typical_run_seconds(dag_ids: list[str], now: datetime | None = None) -> dict[str, float]:
    """The median duration of each DAG's last TYPICAL_RUNS successful runs in the window.

    One query for the whole fleet: a window function keeps at most TYPICAL_RUNS rows
    per DAG, so DAGs that run every few minutes don't bring back thousands of rows.
    DAGs without a successful run in the window are left out.
    """
    from airflow.models.dagrun import DagRun
    from airflow.utils.session import create_session
    from sqlalchemy import func, select

    if not dag_ids:
        return {}
    since = (now or datetime.now(timezone.utc)) - timedelta(days=WINDOW_DAYS)
    ranked = (
        select(
            DagRun.dag_id,
            DagRun.start_date,
            DagRun.end_date,
            func.row_number()
            .over(partition_by=DagRun.dag_id, order_by=DagRun.end_date.desc())
            .label("n"),
        )
        .where(DagRun.dag_id.in_(dag_ids), DagRun.state == "success", DagRun.end_date >= since)
        .subquery()
    )
    with create_session() as session:
        rows = session.execute(
            select(ranked.c.dag_id, ranked.c.start_date, ranked.c.end_date).where(
                ranked.c.n <= TYPICAL_RUNS
            )
        ).all()
    return median_seconds(rows)


def success_rate(succeeded: int, failed: int) -> float | None:
    finished = succeeded + failed
    return round(succeeded / finished * 100, 1) if finished else None


def dag_health(dag_id: str, now: datetime | None = None) -> dict[str, Any]:
    from airflow.models.dagrun import DagRun
    from airflow.models.taskinstance import TaskInstance
    from airflow.utils.session import create_session
    from sqlalchemy import case, func, select

    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=WINDOW_DAYS)
    with create_session() as session:
        rows = session.execute(
            select(DagRun.run_id, DagRun.state, DagRun.start_date, DagRun.end_date)
            .where(
                DagRun.dag_id == dag_id,
                DagRun.state.in_(FINISHED),
                DagRun.end_date >= since,
            )
            .order_by(DagRun.end_date.desc())
            .limit(MAX_RUNS)
        ).all()
        runs = [
            {"run_id": run_id, "state": _state(state), "start": start, "end": end}
            for run_id, state, start, end in rows
        ]
        failed_ids = [r["run_id"] for r in runs if r["state"] == "failed"]
        first_failed: dict[str, tuple[datetime | None, str]] = {}
        if failed_ids:
            for run_id, task_id, end in session.execute(
                select(TaskInstance.run_id, TaskInstance.task_id, TaskInstance.end_date).where(
                    TaskInstance.dag_id == dag_id,
                    TaskInstance.run_id.in_(failed_ids),
                    TaskInstance.state == "failed",
                )
            ).all():
                seen = first_failed.get(run_id)
                end = _utc(end)
                if seen is None or (end is not None and (seen[0] is None or end < seen[0])):
                    first_failed[run_id] = (end, task_id)
        tasks_finished, tasks_retried = session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(case((TaskInstance.try_number > 1, 1), else_=0)), 0),
            ).where(
                TaskInstance.dag_id == dag_id,
                TaskInstance.state.in_(FINISHED),
                TaskInstance.end_date >= since,
            )
        ).one()
    for r in runs:
        r["failed_task"] = first_failed.get(r["run_id"], (None, None))[1]
    fresh = freshness(dag_id, now)
    result = describe(runs, int(tasks_finished), int(tasks_retried), now, fresh)
    result["freshness"] = fresh
    return result


def freshness(dag_id: str, now: datetime) -> dict[str, Any] | None:
    """Freshness (see ``dagwick.freshness``), or None when it cannot be read.

    A timetable we cannot read must not hide the rest of the panel, so errors are
    logged and the panel shows the other numbers.
    """
    from airflow.models.serialized_dag import SerializedDagModel

    from dagwick.freshness import dag_freshness

    try:
        sdm = SerializedDagModel.get(dag_id)
        return dag_freshness(dag_id, getattr(sdm, "data", None), now)
    except Exception:
        log.exception("dagwick: could not read freshness for DAG %s", dag_id)
        return None


def fleet_success(dag_ids: list[str], now: datetime | None = None) -> dict[str, dict[str, Any]]:
    from airflow.models.dagrun import DagRun
    from airflow.utils.session import create_session
    from sqlalchemy import func, select

    since = (now or datetime.now(timezone.utc)) - timedelta(days=WINDOW_DAYS)
    counts: dict[str, dict[str, int]] = {}
    with create_session() as session:
        for dag_id, state, n in session.execute(
            select(DagRun.dag_id, DagRun.state, func.count())
            .where(
                DagRun.dag_id.in_(dag_ids),
                DagRun.state.in_(FINISHED),
                DagRun.end_date >= since,
            )
            .group_by(DagRun.dag_id, DagRun.state)
        ).all():
            counts.setdefault(dag_id, {})[_state(state)] = int(n)
    return {
        dag_id: {
            "runs": c.get("success", 0) + c.get("failed", 0),
            "success_rate": success_rate(c.get("success", 0), c.get("failed", 0)),
        }
        for dag_id, c in counts.items()
    }
