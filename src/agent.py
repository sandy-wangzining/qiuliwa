"""agent 对外入口：让模型在多个能力之间选。

和 `src/pipeline.py` 的区别：

    pipeline.run()   直接调取数工具，不问模型该不该调。行为固定、无额外 LLM 调用。
    agent.ask()      走 harness 的 loop，模型在取数 / 查知识库之间选。

什么时候用哪个：
  - 只有一种能力时用 pipeline（没有选择要做，多问一次模型是浪费）
  - 有多种能力时用 agent（这才是 loop 存在的意义）

网页和命令行用 agent——因为用户会问"这张表有哪些字段"这类结构问题，
那不是取数，得让模型有能力分流。

## 快路径（2026-09-29）

上面那条"有多种能力时要走 loop"是真的，但**不是每一问都需要**：占绝大多数的
"要一个数"当场就能定下来该调取数工具。所以 `ask()` 先做一次确定性判断
（`_needs_loop`），不需要分流的问题**直连取数工具**，省掉两次没有产出的模型往返：

    路由轮   只为在两个工具里挑一个 —— 而 `_looks_like_data_question` 已经判定了
    收尾轮   模型写的那句"已完成"会被直接丢掉（交付一律用工具原文）

实测一问从 6 次 LLM 调用降到 4 次。判定拿不准时一律走 loop——多花两次调用是小事，
把查结构的问题塞进取数工具、用户拿到一句"未录入"才是大事。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path

from src import audit, pipeline
from src.budgeted_llm import with_budget
from src.config import OUTPUT_DIR, get_settings
from src.conversation import Conversation, Turn
from src.datasource import DataSource
from src.harness import loop
from src.harness.base import ToolContext
from src.harness.budget import Budget
from src.harness.metrics import (
    M_ATTRIBUTION_RECORDS,
    TR_FINAL_ANSWER,
    TR_TOOL_FAILED,
    log_summary,
    seal,
)
from src.harness.registry import ToolRegistry, default_registry, record_tool_call
from src.catalog import KnowledgeBaseError, MetricCatalog
from src.kb import KnowledgeBase
from src.llm import LLMClient, build_llm
from src.models import Intent, QueryConditions
from src.tools.query_metric import NAME as QUERY_METRIC_TOOL

logger = logging.getLogger(__name__)

#: 明显在问**结构**而不是要数字：有哪些表 / 某张表有哪些字段 / 这个指标怎么算 /
#: 数据什么时候产出。命中的一律走循环——只有循环能在两个工具之间挑。
#:
#: **宁可放宽也不收紧**：多走一次循环的代价是两次模型调用，而把"这张表有哪些字段"
#: 直连给取数工具，用户拿到的是"「字段」还没录入知识库"——答非所问，且看不出是系统
#: 判错了。所以连「字段」「说明」「定义」这种只是**可能**指向元信息的词也一并收进来。
_STRUCTURE_QUESTION = re.compile(
    r"(有哪些表|哪些表|表结构|表清单|有哪些字段|哪些字段|字段名|字段含义|字段是什么|字段|"
    r"什么意思|是什么意思|什么是|是什么含义|含义|定义|口径|怎么算|怎么计算|怎么实现|"
    r"怎么来的|有哪些指标|哪些指标|指标清单|指标列表|有哪些维度|什么时候产出|产出时间|"
    r"更新频率|多久更新|血缘|上游|文档|数据字典|按什么拆|怎么拆|能按什么)",
    re.IGNORECASE,
)

#: 省略式追问：单独看没有指标/时间词，但接上一轮才有意义。
#: 只认**明确的追问开头**和句尾的「呢」，避免把「按什么拆」这类元问题
#: 也判成追问——那种问题该交给循环，模型才会去查知识库。
_ELLIPTICAL_FOLLOWUP = re.compile(
    r"^(?:那|这|再|接着|然后|继续|只看|只查|换|改成|按|把|每个|不分|不拆|合起来|所有)|呢\s*[？?]?$"
)


def _needs_loop(question: str, conversation: Conversation | None) -> bool:
    """这一轮要不要走 agent 循环（而不是直连取数工具）。

    走循环只有三个理由，其余一律可以直连：

    1. **像在问结构**（有哪些表 / 有哪些字段 / 口径怎么算）——只有循环能分流；
    2. **像在问归因**（为什么跌 / 什么原因）——报告要模型在循环末尾写，
       工具那一路只会回**数据**；
    3. **上一轮是归因**——追问会继承归因意图（「那9月12到9月20呢」一个归因词都没有），
       直连的话工具会回一份"给模型看的材料"，而这条路上没有人读它。

    **省略式追问是例外**（「那只看 haven 呢」）：它必须接上一轮槽位才有意义，
    而槽位合并只在取数工具里做，所以有上一轮时一律直连。

    拿不准就走循环：多两次调用是小事，把结构问题塞进取数工具才是大事。
    """
    text = (question or "").strip()
    if loop._looks_like_attribution(text) or _STRUCTURE_QUESTION.search(text):
        return True
    previous = conversation.last_intent() if conversation is not None else None
    if previous is not None and previous.attribution:
        return True
    # 省略式追问必须接上一轮槽位才有意义（「那只看waffle_android呢」）。
    # 直连取数工具时 `parse_followup` 会做槽位合并；交给循环的话，
    # 循环的 messages 里没有上一轮上下文，模型只能反问用户。
    if previous is not None and _ELLIPTICAL_FOLLOWUP.search(text):
        return False
    # 既不像要数据、也不像问结构（"你好"这种）→ 交给循环，模型有权自由回复
    return not loop._looks_like_data_question(text)


def ask(
    question: str,
    *,
    llm: LLMClient | None = None,
    kb: MetricCatalog | None = None,
    datasource: DataSource | None = None,
    registry: ToolRegistry | None = None,
    emit=None,
    approve=None,
    today: date | None = None,
    output_dir: Path | None = None,
    conversation: Conversation | None = None,
    budget: Budget | None = None,
    cancel=None,
    source: str = "",
    conditions: QueryConditions | None = None,
    structured: bool = False,
) -> loop.AgentResult:
    """跑一轮 agent。

    `cancel` 是个 `threading.Event`：客户端断开时置位，循环和工具会在下一个
    检查点退出（取数要花钱，用户走了就不该接着烧）。

    `source` 是审计里的"谁"：网页传来源 IP、飞书传 `lark:<chat_id>`、命令行传 `cli`。
    审计表只回答"谁在什么时候查了什么"，不存 SQL 与结果（那些在 history 里）。
    """
    settings = get_settings()
    turn_budget = budget or Budget(
        max_steps=settings.max_agent_steps,
        max_tool_calls_per_tool=settings.max_tool_calls_per_tool,
        attribution_tool_calls=settings.attribution_tool_calls,
        max_seconds=settings.max_agent_seconds,
        max_dialogue_tokens=settings.max_dialogue_tokens,
    )
    try:
        client = llm or build_llm()
    except Exception as e:  # noqa: BLE001 — 配置缺失是最常见的第一次失败
        # 这里必须给一句人话。以前 `build_llm()` 抛的 LLMError 会直接穿出去：
        # 网页那边有外层兜底显示"系统出错：…"，**命令行没有**，用户看到的是栈。
        # 而这句话的真意是"你的 .env 还没配好"——正是新人第一步会踩的地方。
        logger.warning("构建 LLM 客户端失败：%s", e)
        return loop.AgentResult(ok=False, message=f"启动取数失败：{e}", metrics={})
    try:
        knowledge = (kb if kb is not None else KnowledgeBase()).snapshot()
    except KnowledgeBaseError as error:
        return loop.AgentResult(ok=False, message=str(error), metrics={})
    tools = registry or default_registry()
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
        conditions=conditions,
        structured=structured,
        # 这条路上有循环：归因时工具回数据、模型在循环末尾写报告。
        # 飞书那条直接调 `pipeline.run` 的没有这一环，所以那边保持 False。
        #
        # **快路径也置 True**：它虽然不跑循环，但工具要靠这个标志决定"归因做不做得了"。
        # 置 False 的话，一个被判成归因的问题会被工具降级成"这条通道做不了分析"，
        # 而用户明明就在能做的通道里。快路径因此改成"先试，发现是归因就交给循环"。
        loop_driven=True,
    )
    before = len(conversation.turns) if conversation is not None else 0
    loop._sync_deadline(ctx, turn_budget)
    client = with_budget(client, ctx.deadline, ctx.cancelled)
    ctx.llm = client
    result = None
    if conditions is not None or (settings.fast_path and not _needs_loop(question, conversation)):
        # **快路径也要设墙钟截止时刻。** `loop.run` 会自己设（`_sync_deadline`），
        # 但快路径不跑循环——不设的话 `ctx.deadline` 停在默认的 0.0，于是
        # `datasource.execute` 拿不到剩余预算、直接按 `odps_query_timeout_seconds`
        # （默认 900 秒）当 MC 侧超时，`budget.exceeded()` 也**一次都不会被检查**。
        # 而快路径正是绝大多数取数请求走的那条：四层预算里最要紧的那一层在这里等于没有。
        loop._sync_deadline(ctx, turn_budget)
        result = _direct_query(question, tools, ctx, turn_budget)
        if result is not None:
            logger.info("走快路径（直连取数工具）keyword=fast_path")
    if result is None:
        result = loop.run(
            question,
            registry=tools,
            ctx=ctx,
            llm=client,
            model=settings.model_sql,
            budget=turn_budget,
        )

    # 取数工具会自己记轮次（它带着意图槽位和时间基准，最完整）。
    # 走别的工具（查知识库）时没人记——历史里就会多一条"空对话"，
    # 所以这里兜一下：**一轮问答应恰好记一次**。
    metric = result.raw if isinstance(getattr(result, "raw", None), pipeline.PipelineResult) else None
    # 归因的对账区是**整轮**的：每条切片自己带的那份快照会停在它完成的那一刻，
    # 而 `raw` 可能落在某条更早的产物上（最后一片被拒时 `best_raw` 就是上一片成功的那条）
    # ——后面那条失败记录就丢了。以轮次级的桶为准，在**收尾的地方**统一挂上去。
    records = ctx.metrics.get(M_ATTRIBUTION_RECORDS)
    if metric is not None and records:
        metric.queries = list(records)

    # 审计是**旁路**：`record_turn` 内部吞掉所有异常，磁盘满 / 库锁住都只留告警，
    # 绝不能让"记一笔账"把这一轮取数带崩（`web.work` 里存历史也是同样的处置）。
    audit.record_turn(
        question=question,
        result_metrics=result.metrics,
        ok=result.ok,
        source=source,
        conversation_id=conversation.id if conversation is not None else "",
        elapsed_ms=int(turn_budget.elapsed_seconds * 1000),
    )

    if conversation is not None and len(conversation.turns) == before:
        # 归因轮次没有"这一条回答的那条 SQL"——那几条都在 `queries` 对账区里。
        # 留最后一条切片的 SQL 会被读成"整份报告的依据就是它"（现在它只是模型
        # 最后随手问的那一片），所以宁可空着。口径链路同理。
        # 判据用 `attribution`（"这一条出自归因分支"）而**不是 `data_only`**：
        # 后者只在**成功**的切片上为真，而失败的切片同样是归因轮的一部分——
        # 拿它判的话，一条**被拒的试探 SQL** 会被当成"实际执行的 SQL"写进历史
        # （而对账区里另有准确的一条，同一件事出现两个说法）。
        attribution_turn = bool(metric and metric.attribution)
        # **落库的意图要按"这一轮是怎么走的"写，不能照抄最后一条切片的解析结果。**
        # `metric` 是 `best_raw`——归因轮里那是模型**自己写的切片问句**（「9月各产品的
        # 通话订单数」）的产物，它的 `intent.attribution` 来自切片问句、通常是 False。
        # 而下一轮要不要走循环，判据之一正是 `previous.attribution`
        # （`_needs_loop` 第三条）：落错的话，「那9月12到9月20呢」这种追问不再被判成
        # "上一轮是归因"，于是走快路径、工具在 `attribution_mode=False` 下回一个
        # **普通数字**而不是分析报告，界面上完全看不出判错。
        turn_intent = (metric.intent if metric and metric.intent else Intent()).model_copy()
        if attribution_turn:
            turn_intent.attribution = True
        conversation.add(
            Turn(
                question=question,
                intent=turn_intent,
                metric=metric.card.metric if metric and metric.card else "",
                metric_name=metric.card.qualified if metric and metric.card else "",
                partition_clause=(
                    ""
                    if attribution_turn
                    else (metric.result.partition if metric and metric.result else "")
                ),
                resolved_time=metric.resolved_time if metric else "",
                sql="" if attribution_turn else (metric.sql if metric else ""),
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
                # 口径 / 注意事项 / 来源表也要留档：重开会话时它们和数字一样重要
                meta={
                    **(metric.card.archive if metric and metric.card else {}),
                    **({"query_conditions": metric.conditions.model_dump()}
                       if metric and metric.conditions else {}),
                },
            )
        )
    return result


def _direct_query(
    question: str, registry: ToolRegistry, ctx: ToolContext, budget: Budget
) -> loop.AgentResult | None:
    """快路径：直连取数工具跑一轮。**该交给循环时返回 None**。

    三种情况交给循环——判据都指向"这一问其实不该直连"，而不是"这一问失败了"：

      1. 工具不在注册表里（理论上不会，但不能让快路径变成一个静默的空转）；
      2. 工具回的是**材料**（`data_only`）——说明这一轮进的是归因分支，而报告要
         模型读完数据自己写，这件事只有循环能做。交给循环重跑，而不是把带模板
         占位符的材料当答案交出去（飞书那条通道踩过这个坑）；
      3. **失败且连指标卡片都没定位到**（`card is None`）——那说明这一问多半根本
         不是"要某个指标的数值"（典型：把"有哪些指标"问成了数据问题）。交给循环，
         模型有机会改挑 `query_knowledge` 或者换个说法。

    **运营性失败（卡片认出来了，但分区没产出 / 执行报错 / 护栏连续拦下）不交**：
    循环重跑同一份参数只会拿到同一个结果，白白多花几次调用。这类失败工具自己给的
    话已经足够准确（分区没产出 ≠ 0、护栏理由可操作）。
    """
    entry = registry.get(QUERY_METRIC_TOOL)
    if entry is None:
        return None
    budget.count_step()
    result = entry.tool.run({"question": question}, ctx)
    raw = result.raw
    # **这次调用先记账，不管下面走不走得通**：解析、生成、扫分区都已经真发生过了。
    # 让路时不记的话，循环那边的配额和 `tool_calls_total` 都少算一次——而让路之后
    # 循环还会把同一个切片再查一遍（实测两条 SQL 逐字相同），于是同一次提问白扫两遍
    # 分区，账上却只看得到一遍。
    metrics = ctx.metrics
    # 走**同一个记账入口**（循环那边也用它）：两处各记各的时规则会分叉
    record_tool_call(budget, metrics, entry)
    if getattr(raw, "data_only", False):
        logger.info("快路径发现这一轮其实是归因，交给循环 keyword=fast_path_handover")
        return None
    if not result.ok and raw is not None and getattr(raw, "card", None) is None and ctx.conditions is None:
        logger.info("快路径没能定位到指标卡片，交给循环重新分流 keyword=fast_path_handover")
        return None
    metrics.update(loop.budget_metrics(budget))
    seal(metrics, TR_FINAL_ANSWER if result.ok else TR_TOOL_FAILED)
    log_summary(metrics, question=question, elapsed_ms=int(budget.elapsed_seconds * 1000))
    return loop.AgentResult(
        ok=result.ok,
        message=result.message,
        rounds=1,
        tool_calls=[QUERY_METRIC_TOOL],
        metrics=metrics,
        raw=raw,
        steps=["直连取数（快路径）"],
    )
