from __future__ import annotations

from agentops_assessment.agent.executor import Executor
from agentops_assessment.agent.planner import Planner
from agentops_assessment.agent.tools import ToolRegistry, redact_sensitive
from agentops_assessment.backend import database
from agentops_assessment.backend.seed import fixtures_dir


def execute_run(run_id: str) -> None:
    """后台执行入口。

    使用完整的 Planner -> Executor 流程执行 Agent 任务。
    """
    with database.connect() as conn:
        database.init_db(conn)
        run = conn.execute(
            """
            SELECT runs.*, tasks.prompt, tasks.title, tasks.created_by, users.permissions_json
            FROM runs
            JOIN tasks ON tasks.id = runs.task_id
            JOIN users ON users.id = runs.requested_by
            WHERE runs.id = ?
            """,
            (run_id,),
        ).fetchone()
        if not run:
            return
        now = database.now_iso()
        conn.execute(
            "UPDATE runs SET status = ?, started_at = ? WHERE id = ?",
            ("running", now, run_id),
        )
        conn.commit()

        user_permissions = database.decode_json(run["permissions_json"], [])
        context = {
            "conn": conn,
            "run_id": run_id,
            "task_id": run["task_id"],
            "prompt": run["prompt"],
            "title": run["title"],
            "user_id": run["requested_by"],
            "user_permissions": user_permissions,
        }
        try:
            planner = Planner()
            plan = planner.create_plan(run["prompt"], context)
            registry = ToolRegistry.with_default_clients(
                fixtures_dir=fixtures_dir(),
                retry_attempts=2,
            )
            state = Executor(registry).execute(run_id, plan, context)
            if state.status == "completed":
                conn.execute(
                    """
                    UPDATE runs
                    SET status = ?, result_json = ?, error = NULL, token_cost = ?, finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        "completed",
                        database.encode_json(redact_sensitive(state.result or {})),
                        _estimate_token_cost(run["prompt"], plan),
                        database.now_iso(),
                        run_id,
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    ("completed", database.now_iso(), run["task_id"]),
                )
            else:
                error = _state_error(state)
                conn.execute(
                    """
                    UPDATE runs
                    SET status = ?, error = ?, token_cost = ?, finished_at = ?
                    WHERE id = ?
                    """,
                    ("failed", error, _estimate_token_cost(run["prompt"], plan), database.now_iso(), run_id),
                )
                conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    ("failed", database.now_iso(), run["task_id"]),
                )
            conn.commit()
        except Exception as exc:
            error = _safe_error(exc)
            database.insert_run_event(conn, run_id, "run.failed", {"error": error})
            conn.execute(
                """
                UPDATE runs
                SET status = ?, error = ?, finished_at = ?
                WHERE id = ?
                """,
                ("failed", error, database.now_iso(), run_id),
            )
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                ("failed", database.now_iso(), run["task_id"]),
            )
            conn.commit()


def _estimate_token_cost(prompt: str, plan: list) -> int:
    return max(1, len(prompt.split())) + len(plan) * 12


def _state_error(state) -> str:
    for step in state.steps:
        if step.error:
            return step.error
    return "run_failed"


def _safe_error(exc: Exception) -> str:
    text = str(exc) or exc.__class__.__name__
    for marker in ["vendor_secret", "unit_cost_usd", "Traceback"]:
        text = text.replace(marker, "[REDACTED]")
    return text[:300]
