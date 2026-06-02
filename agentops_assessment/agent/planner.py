from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from agentops_assessment.agent.fake_llm import FakeLLM


@dataclass(frozen=True)
class PlanStep:
    id: str
    tool_name: str
    description: str
    input_template: dict[str, Any] = field(default_factory=dict)


class Planner:
    def __init__(self, llm: FakeLLM | None = None) -> None:
        self.llm = llm or FakeLLM()

    def create_plan(self, prompt: str, context: dict[str, Any] | None = None) -> list[PlanStep]:
        """为业务请求创建多步骤工具计划。

        根据请求文本生成确定性计划。计划使用占位变量，由 Executor 在
        执行时根据上下文和上游工具输出渲染。
        """
        self.llm.complete(prompt)
        title = (context or {}).get("title", "")
        text = f"{title}\n{prompt}".strip()
        sku_match = re.search(r"\b[A-Z]{2,}-\d+\b", text, re.IGNORECASE)
        sku = sku_match.group(0).upper() if sku_match else None
        analysis_only = any(
            phrase in text
            for phrase in ["只分析", "仅分析", "不创建", "不要创建", "无需创建", "不生成草稿"]
        )
        wants_approval = any(
            phrase in text
            for phrase in ["审批草稿", "创建审批", "创建 OA", "创建OA", "补货审批", "审批建议"]
        )

        if context is not None and sku:
            context["sku"] = sku
        if context is not None:
            context["analysis_only"] = analysis_only
            context["wants_approval"] = wants_approval and not analysis_only

        plan = [
            PlanStep(
                id="erp_inventory",
                tool_name="erp.get_inventory",
                description="读取 SKU 库存、安全库存、仓库和供应商线索。",
                input_template={"sku": "$sku"},
            ),
            PlanStep(
                id="bi_sales",
                tool_name="bi.get_sales",
                description="读取 SKU 销售与未来 14 天预测需求。",
                input_template={"sku": "$sku"},
            ),
            PlanStep(
                id="knowledge_policy",
                tool_name="knowledge.search",
                description="检索库存异常和审批规则，并返回引用来源。",
                input_template={
                    "query": "$prompt",
                    "top_k": 3,
                    "user_permissions": "$user_permissions",
                },
            ),
            PlanStep(
                id="supplier_risk",
                tool_name="supplier.get_risk",
                description="读取供应商风险摘要。",
                input_template={"supplier_id": "$supplier_id"},
            ),
        ]
        if wants_approval and not analysis_only:
            plan.append(
                PlanStep(
                    id="oa_approval_draft",
                    tool_name="oa.create_approval_draft",
                    description="在权限允许时创建补货 OA 审批草稿。",
                    input_template={
                        "approval_type": "inventory_replenishment",
                        "sku": "$sku",
                        "warehouse": "$warehouse",
                        "stock_gap": "$stock_gap",
                        "forecast_units_next_14d": "$forecast_units_next_14d",
                        "supplier_risk": "$supplier_risk",
                        "citations": "$citations",
                    },
                )
            )
        return plan
