"""取数的对外入口 —— 薄兼容层。

真正的实现在 `src/tools/query_metric.py`。搬过去是为了让"取数"成为一个独立的**能力**，
能被 harness 的 loop 当作工具选择，而不是主干里一段写死的流程。

这里保留一层是因为网页、命令行和 56 个测试都在调 `pipeline.run()`——
内部怎么重构是内部的事，接口不该跟着变。

**行为与重构前完全一致**，56 个测试是这条约束的验收标准。
"""

from __future__ import annotations

import json
import time

from datetime import date
from pathlib import Path

from src.catalog import MetricCatalog
from src.conversation import Conversation, Turn
from src.config import get_settings
from src.datasource import DataSource
from src import audit
from src.harness.base import ToolContext
from src.llm import LLMClient
from src.models import Intent, QueryConditions
from src.tools.query_metric import (
    NAME as TOOL_NAME,
)
from src.tools.query_metric import (
    PipelineResult,
    QueryMetricTool,
    resolve_time_safe,
)

__all__ = ["TOOL_NAME", "PipelineResult", "record_turn", "resolve_time_safe", "run"]

_TOOL = QueryMetricTool()


def record_turn(
    conversation: Conversation | None,
    question: str,
    *,
    answer: str,
    ok: bool,
    metric: PipelineResult | None,
    attribution_turn: bool,
) -> Turn | None:
    """在**最终答复边界**记一轮历史。agent 与飞书直连共用这一份。

    为什么不能由取数工具记：一轮里工具可能被调用多次（归因切片、模型换口径
    再查一次），中间产物不是用户看到的最终回答。在工具里记会留下多条半成品，
    且下一轮的 `last_intent()` 会继承一条不该存在的伪上下文。

    `attribution_turn=True` 时（模型在循环末尾写报告的那一轮），SQL / 分区 /
    图表属于**某一片**查询、不是整份报告的依据，所以留空；那几条查询在
    `queries` 对账区里逐条保留。
    """
    if conversation is None:
        return None
    source = metric.intent if metric is not None and metric.intent is not None else Intent()
    intent = source.model_copy()
    if attribution_turn:
        intent.attribution = True
    card = metric.card if metric is not None else None
    turn = Turn(
        question=question,
        intent=intent,
        metric=card.metric if card else "",
        metric_name=card.qualified if card else "",
        partition_clause=(
            "" if attribution_turn else (metric.result.partition if metric and metric.result else "")
        ),
        resolved_time=metric.resolved_time if metric else "",
        sql="" if attribution_turn else (metric.sql if metric else ""),
        # 图也要带上：归因轮那条「卡片没有可拆维度 → 改给趋势」的回答是走
        # 兜底记进来的，丢了它重开会话就没图了
        chart_json=(
            json.dumps(metric.option, ensure_ascii=False) if metric and metric.option else ""
        ),
        queries=[query.model_dump() for query in metric.queries] if metric else [],
        answer=answer,
        ok=ok,
        is_followup=metric.is_followup if metric else False,
        # 口径 / 注意事项 / 来源表也要留档：重开会话时它们和数字一样重要
        meta={
            **(card.archive if card else {}),
            **({"query_conditions": metric.conditions.model_dump()}
               if metric and metric.conditions else {}),
            # 口径版本：与 resolved_time（实际统计日期）一起回答
            # 「这一轮的数字是什么时候、按什么口径算的」。
            **({"caliber": card.caliber} if card else {}),
        },
    )
    conversation.add(turn)
    return turn


def run(
    question: str,
    *,
    llm: LLMClient | None = None,
    kb: MetricCatalog | None = None,
    datasource: DataSource | None = None,
    emit=None,
    approve=None,
    today: date | None = None,
    output_dir: Path | None = None,
    conversation: Conversation | None = None,
    source: str = "",
    conditions: QueryConditions | None = None,
    structured: bool = False,
) -> PipelineResult:
    """跑一轮取数。依赖传 None 表示用默认的——构造时机与重构前一致。

    **这里也要落审计**：网页与命令行走 `agent.ask`（那边已经记了），而飞书机器人
    走的是这条——不记的话，飞书里问过的那些在审计表里就是空缺，而"谁查了什么"
    恰恰在多人用的通道上最要紧。
    """
    started = time.monotonic()
    ctx = ToolContext(
        kb=kb,
        datasource=datasource,
        llm=llm,
        emit=emit,
        conversation=conversation,
        today=today,
        output_dir=output_dir,
        approve=approve,
        conditions=conditions,
        structured=structured,
        deadline=started + get_settings().max_agent_seconds,
    )
    result = _TOOL.run({"question": question}, ctx)
    metric = result.raw if isinstance(result.raw, PipelineResult) else None
    # **最终答复边界单点记轮次**：飞书直连没有 agent 循环，此前这条路要么由工具
    # 记（归因降级后轮次为 0、会话为空）、要么根本没人记。放在这里，一问一行，
    # 且记录的就是用户最终拿到的回答。
    record_turn(
        conversation,
        question,
        answer=result.message,
        ok=bool(result.ok),
        metric=metric,
        # 直连通道不做归因报告（`loop_driven=False`），数据 + 说明就是最终答案，
        # 所以 SQL / 分区 / 图表照常留档。
        attribution_turn=False,
    )
    # 旁路记账：`record_turn` 内部吞异常，绝不会把这一轮带崩
    audit.record_turn(
        question=question,
        result_metrics={},  # 这条路没有循环/预算那套指标（终止原因留空）
        ok=bool(getattr(result, "ok", False)),
        source=source,
        conversation_id=conversation.id if conversation is not None else "",
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
    # `raw` 在"参数就不合法"那条路径上是 `None`（工具根本没跑，也就没有
    # PipelineResult）。直接把它交出去，调用方会在下一次属性访问时炸出
    # `AttributeError: 'NoneType' object has no attribute …`——而真因只是"问题为空"，
    # 一句话能说清。这里补一个带原话的结果，让所有调用方拿到同一个形状。
    if result.raw is None:
        return PipelineResult(
            ok=False,
            question=question,
            message=result.message,
            conversation_id=conversation.id if conversation is not None else "",
        )
    return result.raw
