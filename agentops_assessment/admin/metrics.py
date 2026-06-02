from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import datetime

from agentops_assessment.backend import database


def build_dashboard(conn: sqlite3.Connection) -> dict:
    task_count = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
    run_count = conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone()["c"]
    failed_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'failed'"
    ).fetchone()["c"]
    completed_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'completed'"
    ).fetchone()["c"]
    token_cost = conn.execute("SELECT COALESCE(SUM(token_cost), 0) AS c FROM runs").fetchone()[
        "c"
    ]
    events = conn.execute("SELECT tool_name FROM run_events WHERE tool_name IS NOT NULL").fetchall()
    tool_counts = Counter(row["tool_name"] for row in events)
    run_rows = conn.execute(
        "SELECT id, status, error, started_at, finished_at, created_at FROM runs"
    ).fetchall()
    durations: list[float] = []
    recent_failures = []
    for row in run_rows:
        if row["started_at"] and row["finished_at"]:
            durations.append(
                (
                    datetime.fromisoformat(row["finished_at"])
                    - datetime.fromisoformat(row["started_at"])
                ).total_seconds()
            )
        if row["status"] == "failed":
            recent_failures.append(
                {
                    "run_id": row["id"],
                    "error": row["error"],
                    "created_at": row["created_at"],
                }
            )
    recent_failures = sorted(recent_failures, key=lambda item: item["created_at"], reverse=True)[:5]
    queued_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'queued'"
    ).fetchone()["c"]
    running_count = conn.execute(
        "SELECT COUNT(*) AS c FROM runs WHERE status = 'running'"
    ).fetchone()["c"]
    permission_denied_count = conn.execute(
        "SELECT COUNT(*) AS c FROM audit_logs WHERE decision = 'deny'"
    ).fetchone()["c"]

    return {
        "task_count": task_count,
        "run_count": run_count,
        "completed_count": completed_count,
        "failed_count": failed_count,
        "failure_rate": failed_count / run_count if run_count else 0,
        "token_cost": token_cost,
        "average_run_seconds": sum(durations) / len(durations) if durations else 0,
        "tool_call_counts": dict(tool_counts),
        "recent_failures": recent_failures,
        "queue_health": {
            "queued_count": queued_count,
            "running_count": running_count,
        },
        "permission_denied_count": permission_denied_count,
        "generated_at": database.now_iso(),
    }
