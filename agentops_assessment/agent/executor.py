from __future__ import annotations

from typing import Any

from agentops_assessment.agent.planner import PlanStep
from agentops_assessment.agent.state import InMemoryRunStateStore, RunState, StepState
from agentops_assessment.agent.tools import ToolRegistry, redact_sensitive
from agentops_assessment.backend import database


class Executor:
    def __init__(
        self,
        registry: ToolRegistry,
        state_store: InMemoryRunStateStore | None = None,
    ) -> None:
        self.registry = registry
        self.state_store = state_store or InMemoryRunStateStore()

    def execute(
        self,
        run_id: str,
        plan: list[PlanStep],
        context: dict[str, Any],
    ) -> RunState:
        """执行计划并持久化步骤状态。

        执行器只消费确定性计划和工具注册表；数据库连接通过 context 传入，
        这样公开 API、后台 worker 和测试都能复用同一条路径。
        """
        state = RunState(
            run_id=run_id,
            status="running",
            steps=[
                StepState(
                    step_id=step.id,
                    tool_name=step.tool_name,
                    status="pending",
                )
                for step in plan
            ],
        )
        self.state_store.save(state)

        conn = context.get("conn")
        outputs: dict[str, dict[str, Any]] = {}
        working = dict(context)

        for step, step_state in zip(plan, state.steps, strict=True):
            args = self._render_args(step.input_template, working)
            if step.tool_name == "oa.create_approval_draft" and "oa:approval:write" not in working.get(
                "user_permissions", []
            ):
                step_state.status = "skipped"
                step_state.error = "missing_permission: oa:approval:write"
                if conn is not None:
                    database.insert_run_event(
                        conn,
                        run_id,
                        "tool.skipped",
                        {
                            "input": redact_sensitive(args),
                            "missing_permissions": ["oa:approval:write"],
                        },
                        tool_name=step.tool_name,
                    )
                    database.insert_audit_log(
                        conn,
                        actor_id=working["user_id"],
                        action="approval.draft.create",
                        resource=run_id,
                        decision="deny",
                        payload={
                            "sku": working.get("sku"),
                            "missing_permissions": ["oa:approval:write"],
                        },
                    )
                continue

            step_state.status = "running"
            try:
                output = self.registry.call(step.tool_name, args)
            except Exception as exc:
                error = self._safe_error(exc)
                step_state.status = "failed"
                step_state.error = error
                state.status = "failed"
                if conn is not None:
                    database.insert_run_event(
                        conn,
                        run_id,
                        "tool.call",
                        {
                            "input": redact_sensitive(args),
                            "error": error,
                            "attempts": self.registry.last_call_attempts.get(step.tool_name, 1),
                        },
                        tool_name=step.tool_name,
                    )
                    database.insert_audit_log(
                        conn,
                        actor_id=working["user_id"],
                        action="tool.call",
                        resource=run_id,
                        decision="deny",
                        payload={"tool_name": step.tool_name, "error": error},
                    )
                self.state_store.save(state)
                return state

            output = redact_sensitive(output)
            outputs[step.id] = output
            step_state.status = "completed"
            step_state.output = output
            self._merge_output(step.tool_name, output, working)
            if conn is not None:
                database.insert_run_event(
                    conn,
                    run_id,
                    "tool.call",
                    {
                        "input": redact_sensitive(args),
                        "output": output,
                        "attempts": self.registry.last_call_attempts.get(step.tool_name, 1),
                    },
                    tool_name=step.tool_name,
                )
                database.insert_audit_log(
                    conn,
                    actor_id=working["user_id"],
                    action="tool.call",
                    resource=run_id,
                    payload={
                        "tool_name": step.tool_name,
                        "sku": working.get("sku"),
                    },
                )
                if step.tool_name == "oa.create_approval_draft":
                    database.insert_audit_log(
                        conn,
                        actor_id=working["user_id"],
                        action="approval.draft.create",
                        resource=run_id,
                        payload={
                            "sku": working.get("sku"),
                            "approval_type": args.get("approval_type"),
                        },
                    )

        state.status = "completed"
        state.result = self._build_result(working)
        self.state_store.save(state)
        return state

    def _render_args(self, template: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        rendered: dict[str, Any] = {}
        for key, value in template.items():
            if isinstance(value, str) and value.startswith("$"):
                rendered[key] = context.get(value[1:])
            else:
                rendered[key] = value
        return rendered

    def _merge_output(self, tool_name: str, output: dict[str, Any], context: dict[str, Any]) -> None:
        if tool_name == "erp.get_inventory":
            context.update(
                {
                    "sku": output.get("sku", context.get("sku")),
                    "warehouse": output.get("warehouse"),
                    "stock_gap": output.get("stock_gap"),
                    "supplier_id": output.get("supplier_id"),
                    "current_stock": output.get("current_stock"),
                    "safety_stock": output.get("safety_stock"),
                }
            )
        elif tool_name == "bi.get_sales":
            context["forecast_units_next_14d"] = output.get("forecast_units_next_14d")
            context["stockout_risk"] = output.get("stockout_risk")
        elif tool_name == "knowledge.search":
            context["citations"] = output.get("citations", [])
            context["knowledge_answer"] = output.get("answer", "")
            context["filtered_doc_ids"] = output.get("filtered_doc_ids", [])
        elif tool_name == "supplier.get_risk":
            context["supplier_risk"] = output
        elif tool_name == "oa.create_approval_draft":
            context["approval_draft_id"] = output.get("approval_draft_id")

    def _build_result(self, context: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "sku": context.get("sku"),
            "warehouse": context.get("warehouse"),
            "stock_gap": context.get("stock_gap"),
            "forecast_units_next_14d": context.get("forecast_units_next_14d"),
            "supplier_risk": context.get("supplier_risk", {}),
            "citations": context.get("citations", []),
            "recommended_action": (
                "create_replenishment_approval"
                if context.get("wants_approval") and not context.get("analysis_only")
                else "replenishment_analysis"
            ),
        }
        if context.get("approval_draft_id"):
            result["approval_draft_id"] = context["approval_draft_id"]
        if context.get("filtered_doc_ids"):
            result["filtered_doc_ids"] = context["filtered_doc_ids"]
        return redact_sensitive(result)

    def _safe_error(self, exc: Exception) -> str:
        text = str(exc) or exc.__class__.__name__
        for prefix in ["vendor_secret", "unit_cost_usd", "Traceback"]:
            text = text.replace(prefix, "[REDACTED]")
        return text[:300]
