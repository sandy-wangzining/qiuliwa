"""取数工具：自然语言 → SQL → 数字 → 图表。

**这个工具内部是固定路径，不是自由循环。**

为什么这件事重要：护栏、分区存在性检查、口径强制注入、实体字典查表、图表数据点数
校验——这些是**约束**，不是**能力**。约束必须在代码里强制执行，不能让模型选择要不要做。
把护栏做成一个模型可以跳过的工具，等于把安全检查降级成建议；而取数系统最危险、
最难发现的失败恰恰是"跑通了但数不对"（口径漂移、范围漂移），用户看不出来。

所以工具对外只有一个入口「查这个问题」，对内走完 8 步，中间没有模型插手的余地：

    [1] 意图解析      LLM  → 槽位（有上一轮时做槽位合并）
    [2] 指标定位      代码 → 卡片
    [3] 实体解析      代码 → 只查字典，查不到就报错
    [4] 时间换算      代码 → 分区字面量 + 存在性检查
    [5] SQL 生成      LLM  → prompt 由卡片 + 字段清单填出
    [6] 护栏校验      代码 → 五类静态检查
    [7] 执行          代码 → 数据源
    [8] 呈现          解读 + 图表

唯一的循环嵌在 [5][6][7]：`生成 → 校验 → 失败带错误重来`，硬上限 max_sql_retry 次。
错误信息原样回灌下一轮 prompt——这是循环真正产生价值的地方。
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from src import chart as chart_mod
from src import generate, interpret, multitable, notify, parse, retrieve
from src.config import OUTPUT_DIR, get_settings
from src.conversation import Conversation, Turn
from src.datasource import DataSource, build_datasource, to_query_result
from src.entity import filter_fragments as entity_filter_fragments
from src.entity import resolve_entity
from src.guard import check_sql, ensure_limit, qualify_tables
from src.harness.base import ToolContext, ToolResult
from src.harness.metrics import ERR_INVALID_CALL, ERR_TOOL_FAILED
from src.kb import KnowledgeBase, KnowledgeBaseError, MetricNotRecorded
from src.llm import LLMClient, build_llm, public_error_text
from src.models import Intent, MetricCard, QueryResult
from src.partition import PartitionNotReady, resolve_partition_multi, resolve_partition_or_raise

logger = logging.getLogger(__name__)

Emitter = Callable[[str, str], None]
Approver = Callable[[str], bool]  # (sql) -> 是否执行。给命令行"先看 SQL 再执行"用

NAME = "query_metric"

# 生成的 SQL 统一补这个项目前缀，保证能直接拿去复现
PROJECT = "sitindw"


def _stable_id(text: str) -> str:
    """稳定的短 ID。不能用内置 hash()——它每进程随机化，同一个问题会生成不同文件名。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:12]


def _artifact_name(question: str) -> str:
    """图表文件名 = 问题指纹 + 随机后缀。

    网页把 `output/` 整个挂成静态目录，而文件名以前就是 md5(问题) 的前 12 位——
    只要猜到（或者听人说过）别人问的是哪句话，就能直接打开那次查询的 HTML，
    里面带着明细数据和 SQL。随机后缀让它变成"猜不到就拿不到"。
    指纹仍然留着：排查时一眼能看出两份产物是同一个问题。
    """
    return f"{_stable_id(question)}-{secrets.token_hex(4)}.html"


def _slot_summary(intent: Intent) -> str:
    parts = [f"指标={intent.metric}"]
    if intent.time.expr:
        parts.append(f"时间={intent.time.expr}")
    if intent.dimensions:
        parts.append(f"维度={'、'.join(intent.dimensions)}")
    if intent.entity:
        parts.append(f"实体={intent.entity.value}")
    return "，".join(parts)


def _resolve_followup_dimensions(
    intent: Intent,
    card: MetricCard,
    kb: KnowledgeBase,
    is_followup: bool,
    previous: Intent | None,
    note,
) -> list[str]:
    """追问时，继承来的维度可能在新指标上不存在。

    例：上一轮问"各产品的通话收入"（维度 app_name），这一句说"换成投放花费"——
    app_name 在投放表里没有。这种情况**丢掉该维度并明确告知**，而不是报错把用户挡在门外；
    但如果维度是用户这次明确说的，仍然严格校验（说明他真想要这个拆解）。
    """
    try:
        return retrieve.resolve_dimensions(card, intent.dimensions, kb)
    except KnowledgeBaseError:
        if not is_followup or previous is None:
            raise
        inherited = [d for d in intent.dimensions if d in previous.dimensions]
        if not inherited:
            raise
        note(
            "retrieve",
            f"指标换成 {card.metric}，它不支持继承来的维度（{'、'.join(inherited)}），已忽略",
        )
        logger.info("追问丢弃不适用维度 metrics=%s dropped=%s", card.metric, inherited)
        remaining = [d for d in intent.dimensions if d not in inherited]
        return retrieve.resolve_dimensions(card, remaining, kb)


@dataclass
class PipelineResult:
    """取数工具的产物。字段保持与重构前一致——外部入口和测试都依赖它。"""

    ok: bool
    question: str
    message: str = ""  # 给用户看的话（失败时是原因，成功时是解读）
    sql: str = ""
    result: QueryResult | None = None
    option: dict | None = None
    card: MetricCard | None = None
    intent: Intent | None = None
    partition_note: str = ""
    html_path: Path | None = None
    steps: list[str] = field(default_factory=list)
    conversation_id: str = ""
    is_followup: bool = False
    resolved_time: str = ""


def _noop(step: str, message: str) -> None:
    return None


class QueryMetricTool:
    """查一个指标的具体数值。"""

    name = NAME

    def spec(self) -> dict[str, Any]:
        return {
            "name": NAME,
            "description": (
                "查询数仓里的具体数值。当用户想要「某个指标是多少」时用它，"
                "例如「昨天各渠道的投放花费」「近7天通话收入趋势」「上个月支付金额」。"
                "用户没指明时间时默认查昨天；没说拆解维度时给一个汇总值。\n"
                "注意区分：如果用户问的是「某张表有哪些字段」「有哪些指标可以用」"
                "「这个字段什么意思」，那是在问结构不是要数字，应该用 query_knowledge。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": (
                            "用户的原始问题，**原样传入，不要改写、不要补全**。"
                            "工具内部会自己做歧义消解和多轮上下文合并，"
                            "改写反而会丢掉用户的原话线索。"
                        ),
                    }
                },
                "required": ["question"],
            },
        }

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        question = str(args.get("question") or "").strip()
        if not question:
            return ToolResult(
                ok=False, message="没收到要查的问题", error_type=ERR_INVALID_CALL
            )
        # 走 pipeline / 飞书时绕过了 agent 那层，这里自己对齐一次磁盘上的知识库
        if ctx.kb is not None:
            ctx.kb.refresh_if_changed()
        try:
            result = self._run(
                question,
                llm=ctx.llm,
                kb=ctx.kb,
                datasource=ctx.datasource,
                emit=ctx.emit,
                approve=ctx.approve,
                today=ctx.today,
                output_dir=ctx.output_dir,
                conversation=ctx.conversation,
                is_cancelled=ctx.cancelled,
            )
        except Exception as e:
            # `_run_impl` 已经接住了知识库 / 时间 / 业务类异常；能走到这里的是没预料到的
            # （LLM 网关超时、pydantic 校验失败、驱动抛的怪东西）。
            #
            # 为什么必须在这里兜：这个工具有两个入口。走 agent 的有 `loop._safe_run`
            # 兜底，走 `pipeline.run` 的（飞书通道）没有——异常会一路穿透到
            # `handle_question` 的线程里，用户那边是**完全静默**：没有回复，没有报错。
            logger.exception("取数工具未捕获异常")
            result = PipelineResult(
                ok=False,
                question=question,
                # 抹掉密钥形态的片段：这句话会进 SSE、进会话历史
                message=f"取数过程中出错：{public_error_text(e)}",
                steps=[f"未捕获异常：{type(e).__name__}"],
            )
        return ToolResult(
            ok=result.ok,
            message=result.message,
            data={"sql": result.sql, "row_count": result.result.row_count if result.result else 0},
            raw=result,
            error_type="" if result.ok else ERR_TOOL_FAILED,
            # 成功时这个 message 就是完整回答（数字 + 口径），直接交付，不让模型复述
            is_final=result.ok,
        )

    def _run(
        self,
        question: str,
        *,
        llm: LLMClient | None = None,
        kb: KnowledgeBase | None = None,
        datasource: DataSource | None = None,
        emit: Emitter | None = None,
        approve: Approver | None = None,
        today: date | None = None,
        output_dir: Path | None = None,
        conversation: Conversation | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> PipelineResult:
        """跑一轮取数，并把这一轮记进会话。

        失败的轮次**也记**——这样下一轮才知道"上一轮没成"，从零解析而不是继承一个
        半截的槽位。`Conversation.last_intent()` 会跳过失败的轮次。
        """
        result = _run_impl(
            question,
            llm=llm,
            kb=kb,
            datasource=datasource,
            emit=emit,
            approve=approve,
            today=today,
            output_dir=output_dir,
            conversation=conversation,
            is_cancelled=is_cancelled,
        )
        if conversation is not None:
            result.conversation_id = conversation.id
            conversation.add(
                Turn(
                    question=question,
                    intent=result.intent or Intent(),
                    metric=result.card.metric if result.card else "",
                    metric_name=result.card.qualified if result.card else "",
                    partition_clause=result.result.partition if result.result else "",
                    resolved_time=result.resolved_time,
                    sql=result.sql,
                    chart_json=(
                        json.dumps(result.option, ensure_ascii=False) if result.option else ""
                    ),
                    answer=result.message,
                    ok=result.ok,
                    is_followup=result.is_followup,
                )
            )
        return result


def _run_impl(
    question: str,
    *,
    llm: LLMClient | None = None,
    kb: KnowledgeBase | None = None,
    datasource: DataSource | None = None,
    emit: Emitter | None = None,
    approve: Approver | None = None,
    today: date | None = None,
    output_dir: Path | None = None,
    conversation: Conversation | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> PipelineResult:
    settings = get_settings()
    emit = emit or _noop
    cancelled = is_cancelled or (lambda: False)
    output_dir = output_dir or OUTPUT_DIR
    kb = kb or KnowledgeBase()
    steps: list[str] = []
    # 这两个字段有多条返回路径，统一在这里兜住，免得某条路径漏了
    is_followup = False
    resolved_time = ""

    def _result(**kw) -> PipelineResult:
        return PipelineResult(is_followup=is_followup, resolved_time=resolved_time, **kw)

    def note(step: str, message: str) -> None:
        steps.append(message)
        emit(step, message)

    try:
        # 还没开始就发现客户端走了：连意图解析那一次 LLM 调用都省掉
        if cancelled():
            note("取消", "客户端已断开，本轮不开始")
            return _result(
                ok=False, question=question, message="已取消（客户端断开连接）。", steps=steps
            )

        llm = llm or build_llm()
        datasource = datasource or build_datasource()

        # ---- [1] 意图解析 ----
        # 有上一轮就做"槽位合并"而不是从零解析——"近7天呢"单独看没有指标，
        # 接上上一轮才有意义。判断是接上还是换话题交给 LLM，代码不猜。
        note("parse", "正在理解你的问题…")
        previous = conversation.last_intent() if conversation else None
        if previous is not None:
            intent, is_followup = parse.parse_followup(
                question, previous, llm, settings.model_parse or settings.model_sql, kb.cards
            )
            if is_followup:
                note(
                    "parse",
                    f"接着上一轮（{previous.metric}）问：{_slot_summary(intent)}",
                )
            else:
                note("parse", "看起来是新话题，不继承上一轮")
        else:
            intent = parse.parse_intent(
                question, llm, settings.model_parse or settings.model_sql, kb.cards
            )

        if "metric" in intent.missing:
            return _result(
                ok=False,
                question=question,
                message="没听出你要查哪个指标。可以说「查一下 sitin 昨天的通话收入」这样。",
                intent=intent,
                steps=steps,
                conversation_id=conversation.id if conversation else "",
            )
        if not is_followup:
            note("parse", f"想查的指标：{intent.metric}")

        # ---- [2] 指标定位 + 上下文组装 ----
        card = retrieve.locate_metric(intent.metric, kb)
        if card.is_multi_table:
            # 多表指标的产出维度由关联规则决定，不接用户指定的维度——
            # 关联必须按 keys 对齐，凭空少一个维度就跟另一边对不上了。
            # 卡片写错的话在这里就拦住：等 SQL 报错时错误信息指向的是 SQL 语法，
            # 而真正的问题在卡片里。
            problems = multitable.validate_card(card, kb)
            if problems:
                return _result(
                    ok=False,
                    question=question,
                    message=(
                        f"指标卡片「{card.qualified}」的关联规则有问题，先修卡片：\n"
                        + "\n".join(f"· {problem}" for problem in problems)
                    ),
                    steps=steps,
                )
            dimensions = multitable.output_dimensions(card)
            ctx = retrieve.build_multi_context(card, kb)
            source_note = " + ".join(card.tables)
        else:
            dimensions = _resolve_followup_dimensions(intent, card, kb, is_followup, previous, note)
            ctx = retrieve.build_context(card, dimensions, kb)
            source_note = card.source_table
        note(
            "retrieve",
            f"命中指标卡片 {card.qualified}，口径：{card.definition}（来源 {source_note}）",
        )

        # ---- [3] 实体解析：只查字典，不猜 ----
        entity_filters = resolve_entity(intent.entity, kb)
        entity_error = _entity_filter_error(entity_filters, card, kb)
        if entity_error:
            # 用户指定了实体、但这张卡片落不下这个条件。以前两种情况都是静默错数：
            #   多表卡片——SQL 由代码拼，实体过滤**根本进不去 SQL**，
            #             "haven 的退款率"会返回全平台的数
            #   单表卡片——列不存在时执行才报错，烧满三次重试后说"交给人工看一下"，
            #             把一个"做不到"说成了"偶发故障"
            return _result(
                ok=False, question=question, message=entity_error, card=card, intent=intent, steps=steps
            )
        if entity_filters:
            note("entity", f"实体过滤：{', '.join(f'{k}={v}' for k, v in entity_filters.items())}")

        # ---- [4] 时间换算 + 分区存在性检查 ----
        time_slot = resolve_time_safe(intent, card, today)
        resolved_time = time_slot.resolved
        partition_key = card.partition.key
        try:
            if card.is_multi_table:
                # 每张分量表都要确认产出——一边有数一边没数时算出来的比率
                # 看着像个正常数字，实际毫无意义
                p_start, p_end, partition_note = resolve_partition_multi(
                    time_slot,
                    card.tables,
                    datasource,
                    partition_key=partition_key,
                    fallback_days=settings.partition_fallback_days,
                )
            else:
                p_start, p_end, partition_note = resolve_partition_or_raise(
                    time_slot,
                    card.source_table,
                    datasource,
                    partition_key=partition_key,
                    fallback_days=settings.partition_fallback_days,
                )
        except PartitionNotReady as e:
            return _result(
                ok=False, question=question, message=str(e), card=card, intent=intent, steps=steps
            )
        partition_clause = (
            f"{partition_key} = '{p_start}'"
            if p_start == p_end
            else f"{partition_key} >= '{p_start}' AND {partition_key} <= '{p_end}'"
        )
        note(
            "partition",
            f"统计分区 {partition_clause}" + (f"｜{partition_note}" if partition_note else ""),
        )

        # ---- [5][6][7] 生成 → 校验 → 执行（唯一的有界重试循环）----
        allowed = kb.allowed_table_names()
        row_limit = settings.row_limit
        error_feedback = ""
        sql = ""
        df = None
        for attempt in range(1, settings.max_sql_retry + 1):
            # 客户端已经走了就别接着花钱：每一次重试都是一次 LLM 调用，
            # 执行还是一次按扫描量计费的查询。
            if cancelled():
                note("取消", "客户端已断开，停止生成 / 执行")
                return _result(
                    ok=False,
                    question=question,
                    message="已取消（客户端断开连接）。",
                    sql=sql,
                    card=card,
                    intent=intent,
                    steps=steps,
                )
            if card.is_multi_table:
                # 多表指标的 SQL 由代码按卡片的关联规则拼，不给模型插手的机会——
                # 关联键漏一个、左右表调个顺序，数字就虚高几倍而界面看不出来。
                # 所以这里没有"重试"：拼装是确定性的，重试只会得到同一条 SQL。
                note("generate", "按指标卡片的关联规则拼装 SQL…")
                sql = multitable.build_sql(card, partition_clause, kb)
            else:
                note("generate", f"生成 SQL（第 {attempt} 次）…")
                sql = generate.generate_sql(
                    question,
                    ctx,
                    intent,
                    partition_clause,
                    entity_filters,
                    row_limit,
                    llm,
                    settings.model_sql,
                    error_feedback=error_feedback,
                )
            # 补全项目前缀：模型经常只写表名不写 sitindw.，在项目内跑能通，
            # 但用户拿这条 SQL 去 DataWorks 控制台复现就失败，也对不上知识库里的表名
            sql = qualify_tables(sql, project=PROJECT)
            verdict = check_sql(
                sql,
                allowed,
                partition_key=partition_key,
                # 卡片声明的口径过滤必须真的出现在 SQL 里——只写在 prompt 里挡不住漏写。
                # 多表卡片的过滤写在每个分量上，所以统一走 declared_filters 搬运一次。
                #
                # 实体过滤（用户指定的 app / 渠道）一并核对：它不是卡片口径，但同样是
                # "漏了就静默换了个数"——用户问"haven 的支付金额"而模型没锁 app，
                # 拿到的就是全平台的金额。
                required_filters=[
                    *multitable.declared_filters(card, partition_clause),
                    *entity_filter_fragments(entity_filters),
                ],
                # 代码算好的区间，用来核对 SQL 没把范围写飞（写 20200101 会扫两年）
                partition_range=(p_start, p_end),
            )
            if not verdict.ok:
                note("guard", f"护栏拦下：{verdict.reason}")
                logger.warning("SQL 校验未通过（第 %d 次）：%s", attempt, verdict.reason)
                if card.is_multi_table:
                    # 拼装是确定性的，重试没有意义——直接如实报错，别演三遍
                    return _result(
                        ok=False,
                        question=question,
                        message=(
                            f"按卡片拼出来的 SQL 没过护栏，这多半是卡片写错了：\n"
                            f"{verdict.reason}\n\n拼出来的 SQL：\n{sql}"
                        ),
                        sql=sql,
                        card=card,
                        intent=intent,
                        steps=steps,
                    )
                error_feedback = f"SQL 校验未通过：{verdict.reason}"
                continue

            note("guard", "护栏校验通过")
            if approve is not None and not approve(sql):
                return _result(
                    ok=False,
                    question=question,
                    message="已取消执行。",
                    sql=sql,
                    card=card,
                    intent=intent,
                    steps=steps,
                )
            try:
                df = datasource.execute(ensure_limit(sql, row_limit, partition_key))
                invented = _invented_measures(df, card, dimensions)
                if invented:
                    # 用户一次问了多个指标时，模型会"顺手"把没有卡片的那个也算出来：
                    # 「昨天各渠道的支付金额和付费率」→ 它可能用 count(distinct user_id)/count(1)
                    # 自己拼一个付费率。表名合法、分区合法、口径过滤也都在，护栏拦不住，
                    # 而那一列的口径是模型当场发明的——数字看着和其它列一模一样。
                    # 喂回去让它删掉，而不是留着这一列进结果。
                    error_feedback = (
                        f"结果里多出了卡片没有定义的列：{'、'.join(invented)}。"
                        f"这个指标的 SQL 只能算出 {card.metric} 这一个度量列，"
                        f"不要用已知字段自己拼比率或汇总——那样算出来的数口径是编的。"
                        f"用户问的其它指标如果知识库里没有，删掉它，另行说明未录入"
                    )
                    note("guard", f"拦下模型自行发明的指标列：{'、'.join(invented)}")
                    logger.warning("结果含未声明的度量列：%s", invented)
                    df = None
                    continue
                break
            # 数据源会抛各种驱动异常，这里全接住——错误信息原样喂回去，不做摘要，
            # 行号、字段名、类型不一致都是修复线索
            except Exception as e:  # noqa: BLE001
                error_feedback = f"执行报错：{str(e)[:500]}"
                note("execute", f"执行失败：{str(e)[:120]}")
                logger.warning("SQL 执行失败（第 %d 次）：%s", attempt, str(e)[:300])
                if card.is_multi_table:
                    # 多表 SQL 是代码按卡片拼的，重试只会得到同一条——烧三次扫描量
                    # 之后跟用户说"重试仍未成功，交给人工看一下"，把一个**卡片配置错误**
                    # 说成了偶发故障。护栏那条分支早就这么短路了，这里补齐。
                    return _result(
                        ok=False,
                        question=question,
                        message=(
                            f"这张多表指标卡片的 SQL 执行失败（拼装是确定性的，重试没有意义）："
                            f"{error_feedback}\n\nSQL：\n{sql}"
                        ),
                        sql=sql,
                        card=card,
                        intent=intent,
                        steps=steps,
                    )

        if df is None:
            return _result(
                ok=False,
                question=question,
                message=(
                    f"重试 {settings.max_sql_retry} 次仍未成功，交给人工看一下。\n\n"
                    f"最后一版 SQL：\n{sql}\n\n最后一次的错误：{error_feedback}"
                ),
                sql=sql,
                card=card,
                intent=intent,
                steps=steps,
            )

        result = to_query_result(df, sql, ctx.table, partition_clause)
        note("execute", f"查询完成，返回 {result.row_count} 行")

        # 结果为空是明确的失败，不是 0
        if result.row_count == 0:
            return _result(
                ok=False,
                question=question,
                message=(
                    f"分区 {partition_clause} 里查不到符合条件的数据。"
                    f"这可能是过滤条件太严，也可能是该区间确实没有数据——"
                    f"请确认一下再重试，我不会把它当成 0 汇报。"
                ),
                sql=sql,
                result=result,
                card=card,
                intent=intent,
                steps=steps,
            )

        # ---- [8] 呈现 ----
        ratio = _ratio_hint(card, result)
        try:
            answer = interpret.interpret(
                question,
                result,
                card.definition,
                llm,
                settings.model_interpret or settings.model_sql,
                measure_name=card.metric,  # 用指标名认出哪一列是度量
                # 比率指标多行时不能求和——要给 sum(分子)/sum(分母)，
                # 拿不到分子分母列就退成"逐行如下"，总之不能给假数
                is_ratio=ratio[0],
                ratio_columns=ratio[1],
            )
            note("interpret", "解读完成")
        # 数已经查到了，解读写不出来不该把数也丢掉——退成只给数字和图表。
        # 和下面图表那步同一个道理，只是这步原来漏了保护。
        except Exception as e:  # noqa: BLE001
            logger.warning("解读失败，降级为只给数字：%s", e)
            note("interpret", f"解读失败，本次只给数字：{str(e)[:120]}")
            try:
                answer = interpret.build_headline(
                    result, card.definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1]
                )
            except Exception as fallback_error:  # noqa: BLE001
                # 连"只给数字"都失败了。**数必须交付**：这里是最后一道，
                # 再让异常穿透出去，用户拿到的是"取数过程中出错"——已经查到的数
                # 连同图表一起丢掉，正好违反这段代码自己的承诺。
                logger.warning("兜底的数字摘要也失败了：%s", fallback_error)
                answer = (
                    f"{card.definition}：查询成功（{result.row_count} 行），"
                    f"但本次没能生成可读的摘要，数据见下表与 SQL。"
                )

        # 数字的"统计范围"必须跟着数字走：这句话会被粘进文档、转发到群里，
        # 光看数字不知道它是哪天的。分区回退时尤其要写——问"昨天"拿到前天的数，
        # 正文不写就是静默错日期（以前只有 SSE 的过程日志和图表页有这行说明）。
        answer = f"{answer}\n\n（统计范围：{partition_clause}"
        answer += f"；{partition_note}）" if partition_note else "）"

        option = None
        html_path = None
        try:
            option = chart_mod.make_option(
                question,
                result,
                llm,
                settings.model_sql,
                settings.max_chart_retry,
                measure_name=card.metric,
            )
            note("chart", "图表已生成")
        # 画不出图不影响给数——数已经查到了，图是呈现层的加分项
        except Exception as e:  # noqa: BLE001
            logger.warning("图表生成失败，降级为只给数据：%s", e)
            note("chart", f"图表生成失败，本次只给数据：{str(e)[:120]}")

        if option is not None:
            title = (
                f"{card.definition}"
                if not dimensions
                else f"{card.definition}（按 {'、'.join(dimensions)}）"
            )
            meta = chart_mod.render_meta(card, result, partition_note, card.refresh)
            html_path = chart_mod.render_html(
                title, option, answer, meta, output_dir / _artifact_name(question)
            )

        return _result(
            ok=True,
            question=question,
            message=answer,
            sql=sql,
            result=result,
            option=option,
            card=card,
            intent=intent,
            partition_note=partition_note,
            html_path=html_path,
            steps=steps,
        )

    except MetricNotRecorded as e:
        # 指标没录入：如实说，绝不挑一张表试。顺手推一条给维护者——
        # 知识库里该有哪些指标是用户问出来的，不问不知道
        try:
            # 排行要排除"已经补上"的旧记录——别名也算补上了，
            # 否则用户按别名问过的那条会永远挂在待办里
            resolved = {card.metric for card in kb.cards}
            resolved |= {alias for card in kb.cards for alias in card.aliases}
            notify.notify_missing_metric(e.metric, question, resolved=resolved)
        except Exception as err:  # noqa: BLE001 — 通知失败绝不能影响给用户回话
            logger.warning("推送未录入指标通知失败：%s", err)
        note("retrieve", f"「{e.metric}」未录入，已通知维护者补充")
        return _result(ok=False, question=question, message=str(e), steps=steps)
    except KnowledgeBaseError as e:
        # 其他知识库问题（表查不到等）：同样如实说
        return _result(ok=False, question=question, message=str(e), steps=steps)
    except ValueError as e:
        return _result(ok=False, question=question, message=str(e), steps=steps)


def _entity_filter_error(filters: dict[str, str], card: MetricCard, kb: KnowledgeBase) -> str:
    """实体过滤落不到这张卡片上时，给一句人话；能落上返回空字符串。

    判"落不下"而不是"猜一个列名去试"，是因为这条链路上静默错数的代价比拒答高：
    用户以为在看 haven 的数，实际是全平台的数，界面上一模一样。
    """
    if not filters:
        return ""
    conditions = "、".join(f"{col} = '{value}'" for col, value in filters.items())

    if card.is_multi_table:
        # 多表卡片的 SQL 由 multitable.build_sql 拼装，它不认识实体过滤——
        # 静默丢掉就等于换了个口径回答
        return (
            f"「{card.metric}」是多表指标，不支持按实体过滤，"
            f"所以给不了「{conditions}」的数据。请去掉实体条件，或换一张单表指标"
        )

    try:
        schema = kb.table(card.source_table)
    except KnowledgeBaseError:
        # 表都不在缓存里是另一类问题，交给后面的链路按原样报错
        return ""
    columns = {c.name.lower() for c in schema.columns} | {p.name.lower() for p in schema.partitions}
    missing = [col for col in filters if col.lower() not in columns]
    if not missing:
        return ""
    return (
        f"这张卡片查的是 {schema.bare_name}，表里没有字段 { '、'.join(missing) }，"
        f"所以没法按「{conditions}」过滤。请去掉实体条件，或换一张带这个字段的指标；"
        f"如果字典里这个实体的 column 写错了，改 knowledge/entities/ 下对应的 yaml"
    )


def _ratio_hint(card: MetricCard, result: QueryResult) -> tuple[bool, tuple[str, str] | None]:
    """这个度量是不是比率？是的话能不能算出有意义的整体值？

    返回 (是不是比率, 分子分母列)。表达式的写法千差万别：
    `refund / payment` 的分子分母就是结果里的列，能算 sum(分子)/sum(分母)；
    而 `sum(revenue) / nullif(sum(spend), 0) AS ug_roas` 的分子分母是聚合式子，
    结果里只有一列 roas。两种都**是**比率，都不能跨行相加——
    区别只是后者算不出整体值，那就退成"逐行如下"。
    """
    expression = card.compute.expression
    is_ratio = card.compute.is_ratio
    if is_ratio is None:
        is_ratio = "/" in expression
    if not is_ratio:
        return False, None
    numerator, _, denominator = (part.strip() for part in expression.partition("/"))
    if numerator in result.columns and denominator in result.columns:
        return True, (numerator, denominator)
    return True, None


def _invented_measures(df, card: MetricCard, dimensions: list[str]) -> list[str]:
    """结果里哪些数值列是卡片没声明的——也就是模型自己发明了一个指标。

    只看**数值列**：多一个维度列无所谓（拆多了一列不影响那个数本身），
    但多一个数值列就是多一个口径没经确认的数，而它和其它列长得一模一样。
    多表指标的分量列（分子分母）是卡片声明过的，不算多出来的。

    单表卡片有一个例外：**模型把度量列换了个别名**。卡片写的是
    `sum(amount) AS call_revenue`，模型写成 `AS total_amount`——结果里只有一个
    数值列，值也是对的，那只是命名不同，不是"多算了一个指标"。以前这种情况
    会被判成发明指标、白烧一轮重试，还会把一句莫名其妙的"多出了卡片没有定义的列"
    回灌给模型。判据因此改成：卡片声明的度量列在场（或者压根没出现）时多出来的
    数值列才算发明；没出现且只有一列数值时，那一列就是它的度量列。
    """
    declared = {card.metric.lower(), card.partition.key.lower()}
    declared |= {str(dimension).lower() for dimension in dimensions}
    declared |= {column.name.lower() for column in card.entity_columns}
    declared |= {component.key.lower() for component in card.components}

    numeric = [str(name) for name in df.columns if _is_numeric_column(df[name])]
    extra = [name for name in numeric if name.lower() not in declared]
    if card.is_multi_table:
        return extra
    declared_present = any(name.lower() in declared for name in numeric)
    if not declared_present and len(extra) == 1:
        return []  # 换了别名的同一个度量列，别误伤
    return extra


def _is_numeric_column(series) -> bool:
    values = [value for value in series.tolist() if value is not None]
    return bool(values) and all(interpret.is_number(value) for value in values)


def resolve_time_safe(intent: Intent, card, today: date | None):
    """按卡片声明的时区解析时间——数仓里"昨天"是哪一天，取决于这张表怎么切分区。"""
    from src.partition import resolve_time

    return resolve_time(intent.time.expr, today=today, tz=card.partition.timezone)
