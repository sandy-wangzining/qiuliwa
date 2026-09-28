"""agent 对外入口：让模型在多个能力之间选。

和 `src/pipeline.py` 的区别：

    pipeline.run()   直接调取数工具，不问模型该不该调。行为固定、无额外 LLM 调用。
    agent.ask()      走 harness 的 loop，模型在取数 / 查知识库之间选。

什么时候用哪个：
  - 只有一种能力时用 pipeline（没有选择要做，多问一次模型是浪费）
  - 有多种能力时用 agent（这才是 loop 存在的意义）

网页和命令行用 agent——因为用户会问"这张表有哪些字段"这类结构问题，
那不是取数，得让模型有能力分流。
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from src import pipeline
from src.config import OUTPUT_DIR, get_settings
from src.conversation import Conversation, Turn
from src.datasource import DataSource
from src.harness import loop
from src.harness.base import ToolContext
from src.harness.budget import Budget
from src.harness.registry import ToolRegistry, default_registry
from src.kb import KnowledgeBase
from src.llm import LLMClient, build_llm
from src.models import Intent

logger = logging.getLogger(__name__)


def ask(
    question: str,
    *,
    llm: LLMClient | None = None,
    kb: KnowledgeBase | None = None,
    datasource: DataSource | None = None,
    registry: ToolRegistry | None = None,
    emit=None,
    approve=None,
    today: date | None = None,
    output_dir: Path | None = None,
    conversation: Conversation | None = None,
    budget: Budget | None = None,
    cancel=None,
) -> loop.AgentResult:
    """跑一轮 agent。

    `cancel` 是个 `threading.Event`：客户端断开时置位，循环和工具会在下一个
    检查点退出（取数要花钱，用户走了就不该接着烧）。
    """
    settings = get_settings()
    try:
        client = llm or build_llm()
    except Exception as e:  # noqa: BLE001 — 配置缺失是最常见的第一次失败
        # 这里必须给一句人话。以前 `build_llm()` 抛的 LLMError 会直接穿出去：
        # 网页那边有外层兜底显示"系统出错：…"，**命令行没有**，用户看到的是栈。
        # 而这句话的真意是"你的 .env 还没配好"——正是新人第一步会踩的地方。
        logger.warning("构建 LLM 客户端失败：%s", e)
        return loop.AgentResult(ok=False, message=f"启动取数失败：{e}", metrics={})
    # 长命的知识库实例（网页持有导入时那一份）在这里对齐磁盘：
    # 用户刚改完卡片，下一次提问就该用上新卡片，不用重启服务。
    knowledge = kb if kb is not None else KnowledgeBase()
    knowledge.refresh_if_changed()
    ctx = ToolContext(
        kb=knowledge,
        datasource=datasource,
        llm=client,
        emit=emit,
        conversation=conversation,
        today=today,
        output_dir=output_dir or OUTPUT_DIR,
        approve=approve,
        cancel=cancel,
        # 这条路上有循环：归因时工具回数据、模型在循环末尾写报告。
        # 飞书那条直接调 `pipeline.run` 的没有这一环，所以那边保持 False。
        loop_driven=True,
    )
    before = len(conversation.turns) if conversation is not None else 0
    result = loop.run(
        question,
        registry=registry or default_registry(),
        ctx=ctx,
        llm=client,
        model=settings.model_sql,
        budget=budget
        or Budget(
            max_steps=settings.max_agent_steps,
            max_tool_calls_per_tool=settings.max_tool_calls_per_tool,
            attribution_tool_calls=settings.attribution_tool_calls,
            max_seconds=settings.max_agent_seconds,
            max_dialogue_tokens=settings.max_dialogue_tokens,
        ),
    )

    # 取数工具会自己记轮次（它带着意图槽位和时间基准，最完整）。
    # 走别的工具（查知识库）时没人记——历史里就会多一条"空对话"，
    # 所以这里兜一下：**一轮问答应恰好记一次**。
    metric = result.raw if isinstance(getattr(result, "raw", None), pipeline.PipelineResult) else None
    # 归因的对账区是**整轮**的：每条切片自己带的那份快照会停在它完成的那一刻，
    # 而 `raw` 可能落在某条更早的产物上（最后一片被拒时 `best_raw` 就是上一片成功的那条）
    # ——后面那条失败记录就丢了。以轮次级的桶为准，在**收尾的地方**统一挂上去。
    records = ctx.metrics.get("attribution_records")
    if metric is not None and records:
        metric.queries = list(records)

    if conversation is not None and len(conversation.turns) == before:
        # 归因轮次没有"这一条回答的那条 SQL"——那几条都在 `queries` 对账区里。
        # 留最后一条切片的 SQL 会被读成"整份报告的依据就是它"（现在它只是模型
        # 最后随手问的那一片），所以宁可空着。口径链路同理。
        data_only = bool(metric and metric.data_only)
        conversation.add(
            Turn(
                question=question,
                intent=metric.intent if metric and metric.intent else Intent(),
                metric=metric.card.metric if metric and metric.card else "",
                metric_name=metric.card.qualified if metric and metric.card else "",
                partition_clause="" if data_only else (metric.result.partition if metric and metric.result else ""),
                resolved_time=metric.resolved_time if metric else "",
                sql="" if data_only else (metric.sql if metric else ""),
                # 图也要带上：归因轮那条「卡片没有可拆维度 → 改给趋势」的回答是走
                # 兜底记进来的，丢了它重开会话就没图了
                chart_json=(
                    json.dumps(metric.option, ensure_ascii=False)
                    if metric and metric.option
                    else ""
                ),
                queries=[q.model_dump() for q in metric.queries] if metric else [],
                answer=result.message,
                ok=result.ok,
                is_followup=metric.is_followup if metric else False,
            )
        )
    return result
