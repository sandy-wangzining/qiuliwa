"""取数的对外入口 —— 薄兼容层。

真正的实现在 `src/tools/query_metric.py`。搬过去是为了让"取数"成为一个独立的**能力**，
能被 harness 的 loop 当作工具选择，而不是主干里一段写死的流程。

这里保留一层是因为网页、命令行和 56 个测试都在调 `pipeline.run()`——
内部怎么重构是内部的事，接口不该跟着变。

**行为与重构前完全一致**，56 个测试是这条约束的验收标准。
"""

from __future__ import annotations

import time

from datetime import date
from pathlib import Path

from src.catalog import MetricCatalog
from src.conversation import Conversation
from src.config import get_settings
from src.datasource import DataSource
from src import audit
from src.harness.base import ToolContext
from src.llm import LLMClient
from src.models import QueryConditions
from src.tools.query_metric import (
    NAME as TOOL_NAME,
)
from src.tools.query_metric import (
    PipelineResult,
    QueryMetricTool,
    resolve_time_safe,
)

__all__ = ["TOOL_NAME", "PipelineResult", "resolve_time_safe", "run"]

_TOOL = QueryMetricTool()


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
        return PipelineResult(ok=False, question=question, message=result.message)
    return result.raw
