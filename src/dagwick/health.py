from __future__ import annotations

import logging
import statistics
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

WINDOW_DAYS = 30
RECENT_DAYS = 7
MAX_RUNS = 500
MIN_RUNS_FOR_TREND = 3
TYPICAL_RUNS = 20  # the last successful runs that make "a typical run" for the checks
FINISHED = ("success", "failed")
TOP_FAILING_TASKS = 3  # culprit tasks shown in the Run health panel
MAX_FAILED_TASKS = (
    2000  # failed task instances read per DAG (mapped tasks can fail many times per run)
)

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
    trend = None
    if len(recent) >= MIN_RUNS_FOR_TREND and len(earlier) >= MIN_RUNS_FOR_TREND:
        before = statistics.median(earlier)
        if before > 0:
            trend = round((statistics.median(recent) - before) / before * 100)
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
        "last_state": last[0] if last else None,
        "last_end": _utc(last[2]).isoformat() if last and last[2] else None,
        "truncated": len(runs) >= MAX_RUNS,
    }


def failures(
    runs: Iterable[tuple[str, str, datetime | None]],
    failed_tasks: Iterable[tuple[str, str, int | None, int | None, datetime | None]],
) -> dict[str, Any]:
    """Which tasks make the DAG fail, and whether it is failing right now.

    ``runs`` are ``(run_id, state, end_date)``, newest first. ``failed_tasks`` are
    ``(run_id, task_id, map_index, try_number, end_date)`` for task instances that
    ended ``failed`` (never ``upstream_failed``). Only failed runs in ``runs`` count.
    A mapped task that fails in several map indexes still counts once per run.
    """
    runs = list(runs)
    failed_runs = [run_id for run_id, state, _ in runs if state == "failed"]
    failed_set = set(failed_runs)
    streak_runs: list[str] = []
    for run_id, state, _ in runs:
        if state != "failed":
            break
        streak_runs.append(run_id)
    streak_set = set(streak_runs)

    tasks: dict[str, dict[str, Any]] = {}
    for run_id, task_id, map_index, try_number, end in failed_tasks:
        if run_id not in failed_set:
            continue
        t = tasks.setdefault(task_id, {"runs": set(), "latest": None})
        t["runs"].add(run_id)
        end = _utc(end)
        latest = t["latest"]
        if latest is None or (end is not None and (latest[0] is None or end > latest[0])):
            t["latest"] = (end, run_id, map_index, try_number)

    def entry(task_id: str, t: dict[str, Any]) -> dict[str, Any]:
        end, run_id, map_index, try_number = t["latest"]
        return {
            "task_id": task_id,
            "failed_runs": len(t["runs"]),
            "share_pct": round(len(t["runs"]) / len(failed_runs) * 100, 1),
            "streak_runs": len(t["runs"] & streak_set),
            "last_failed": end.isoformat() if end else None,
            "last_run_id": run_id,
            "last_map_index": map_index if map_index is not None and map_index >= 0 else None,
            "last_try_number": try_number,
        }

    def rank(e: dict[str, Any]) -> tuple[int, int, float, str]:
        newest = tasks[e["task_id"]]["latest"][0]
        return (
            -e["failed_runs"],
            -e["streak_runs"],
            -(newest.timestamp() if newest else 0.0),
            e["task_id"],
        )

    ranked = sorted((entry(task_id, t) for task_id, t in tasks.items()), key=rank)
    since = _utc(runs[len(streak_runs) - 1][2]) if streak_runs else None
    return {
        "failing_tasks": ranked[:TOP_FAILING_TASKS],
        "failing_tasks_total": len(ranked),
        "failing_streak": (
            {"runs": len(streak_runs), "since": since.isoformat() if since else None}
            if streak_runs
            else None
        ),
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
    from sqlalchemy import and_, case, func, select

    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=WINDOW_DAYS)
    with create_session() as session:
        runs = session.execute(
            select(DagRun.run_id, DagRun.state, DagRun.start_date, DagRun.end_date)
            .where(
                DagRun.dag_id == dag_id,
                DagRun.state.in_(FINISHED),
                DagRun.end_date >= since,
            )
            .order_by(DagRun.end_date.desc())
            .limit(MAX_RUNS)
        ).all()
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
        failed_tasks = session.execute(
            select(
                TaskInstance.run_id,
                TaskInstance.task_id,
                TaskInstance.map_index,
                TaskInstance.try_number,
                TaskInstance.end_date,
            )
            .join(
                DagRun,
                and_(DagRun.dag_id == TaskInstance.dag_id, DagRun.run_id == TaskInstance.run_id),
            )
            .where(
                TaskInstance.dag_id == dag_id,
                TaskInstance.state == "failed",
                DagRun.state == "failed",
                DagRun.end_date >= since,
            )
            .order_by(TaskInstance.end_date.desc())
            .limit(MAX_FAILED_TASKS)
        ).all()
    result = summarise(
        [(_state(state), start, end) for _, state, start, end in runs],
        int(tasks_finished),
        int(tasks_retried),
        now,
    )
    result.update(
        failures([(run_id, _state(state), end) for run_id, state, _, end in runs], failed_tasks)
    )
    result["freshness"] = freshness(dag_id, now)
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
