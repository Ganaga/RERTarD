import os
import calendar as cal
from contextlib import asynccontextmanager
from datetime import date

import psycopg_pool
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

DATABASE_URL = os.environ["DATABASE_URL"]
VALID_BRANCHES = frozenset({"all", "corbeil", "combs", "nord"})

pool: psycopg_pool.ConnectionPool = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    pool = psycopg_pool.ConnectionPool(DATABASE_URL, min_size=1, max_size=5)
    pool.wait()
    yield
    pool.close()


app = FastAPI(lifespan=lifespan)


def _branch_filter(branch: str) -> tuple[str, dict]:
    if branch == "all":
        return "", {}
    return (
        "AND id IN ("
        "  SELECT train_observation_id FROM train_observation_branches"
        "  WHERE branch_code = %(branch)s"
        ")",
        {"branch": branch},
    )


def _month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, cal.monthrange(year, month)[1])


@app.get("/api/stats")
def get_stats(year: int, month: int, branch: str = "all"):
    if branch not in VALID_BRANCHES:
        raise HTTPException(400, "Branche invalide")

    start, end = _month_range(year, month)
    b_sql, b_params = _branch_filter(branch)

    q = f"""
        WITH last_obs AS (
            SELECT DISTINCT ON (service_date, journey_ref)
                id, service_date, journey_ref, current_delay, cancelled
            FROM train_observations
            WHERE service_date BETWEEN %(start)s AND %(end)s
            {b_sql}
            ORDER BY service_date, journey_ref, snapshot_id DESC
        )
        SELECT
            COUNT(*)                                        AS total,
            COUNT(*) FILTER (WHERE cancelled)               AS cancelled,
            COUNT(*) FILTER (WHERE current_delay > 300)     AS delayed_5,
            COUNT(*) FILTER (WHERE current_delay > 600)     AS delayed_10,
            COUNT(*) FILTER (
                WHERE NOT cancelled
                AND (current_delay IS NULL OR current_delay < 300)
            )                                               AS on_time
        FROM last_obs
    """

    with pool.connection() as conn:
        row = conn.execute(q, {"start": start, "end": end, **b_params}).fetchone()

    total = row[0] or 0
    return {
        "total": total,
        "cancelled": row[1] or 0,
        "delayed_5": row[2] or 0,
        "delayed_10": row[3] or 0,
        "on_time": row[4] or 0,
        "pct_on_time": round((row[4] or 0) / total * 100, 1) if total else None,
        "pct_delayed_5": round((row[2] or 0) / total * 100, 1) if total else 0,
        "pct_delayed_10": round((row[3] or 0) / total * 100, 1) if total else 0,
    }


@app.get("/api/calendar")
def get_calendar(year: int, month: int, branch: str = "all"):
    if branch not in VALID_BRANCHES:
        raise HTTPException(400, "Branche invalide")

    start, end = _month_range(year, month)
    b_sql, b_params = _branch_filter(branch)

    q = f"""
        WITH last_obs AS (
            SELECT DISTINCT ON (service_date, journey_ref)
                id, service_date, journey_ref, current_delay, cancelled
            FROM train_observations
            WHERE service_date BETWEEN %(start)s AND %(end)s
            {b_sql}
            ORDER BY service_date, journey_ref, snapshot_id DESC
        )
        SELECT
            service_date,
            COUNT(*)                                        AS total,
            COUNT(*) FILTER (WHERE cancelled)               AS cancelled,
            COUNT(*) FILTER (WHERE current_delay > 300)     AS delayed_5,
            COUNT(*) FILTER (WHERE current_delay > 600)     AS delayed_10
        FROM last_obs
        GROUP BY service_date
        ORDER BY service_date
    """

    with pool.connection() as conn:
        rows = conn.execute(q, {"start": start, "end": end, **b_params}).fetchall()

    return [
        {
            "date": str(row[0]),
            "total": row[1],
            "cancelled": row[2],
            "delayed_5": row[3],
            "delayed_10": row[4],
        }
        for row in rows
    ]


@app.get("/api/day/{date_str}")
def get_day(date_str: str, branch: str = "all"):
    if branch not in VALID_BRANCHES:
        raise HTTPException(400, "Branche invalide")

    try:
        day = date.fromisoformat(date_str)
    except ValueError:
        raise HTTPException(400, "Date invalide (format attendu : YYYY-MM-DD)")

    b_sql, b_params = _branch_filter(branch)

    q = f"""
        WITH last_obs AS (
            SELECT DISTINCT ON (journey_ref)
                id, journey_ref, train_numbers,
                origin_name, destination_name,
                current_delay, cancelled
            FROM train_observations
            WHERE service_date = %(date)s
            {b_sql}
            ORDER BY journey_ref, snapshot_id DESC
        )
        SELECT
            lo.train_numbers,
            lo.origin_name,
            lo.destination_name,
            lo.current_delay,
            lo.cancelled,
            ARRAY_AGG(DISTINCT tob.branch_code)
                FILTER (WHERE tob.branch_code IS NOT NULL) AS branches
        FROM last_obs lo
        LEFT JOIN train_observation_branches tob
            ON tob.train_observation_id = lo.id
        GROUP BY
            lo.train_numbers, lo.origin_name, lo.destination_name,
            lo.current_delay, lo.cancelled
        ORDER BY lo.current_delay DESC NULLS LAST
    """

    with pool.connection() as conn:
        rows = conn.execute(q, {"date": day, **b_params}).fetchall()

    return [
        {
            "train_key": row[0] or "—",
            "origin": row[1],
            "destination": row[2],
            "delay_seconds": row[3],
            "cancelled": row[4],
            "branches": row[5] or [],
        }
        for row in rows
    ]


app.mount("/", StaticFiles(directory="static", html=True), name="static")
