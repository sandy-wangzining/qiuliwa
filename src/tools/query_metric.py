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
    [6] 护栏校验      代码 → 十二类静态检查
    [7] 执行          代码 → 数据源
    [8] 呈现          解读 + 图表

唯一的循环嵌在 [5][6][7]：`生成 → 校验 → 失败带错误重来`，硬上限 max_sql_retry 次。
错误信息原样回灌下一轮 prompt——这是循环真正产生价值的地方。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from src import attribution, generate, interpret, multitable, notify, parse, retrieve
from src import chart as chart_mod
from src.config import OUTPUT_DIR, get_settings
from src.conversation import Conversation, Turn
from src.datasource import DataSource, build_datasource, to_query_result
from src.entity import filter_fragments as entity_filter_fragments
from src.entity import resolve_entity
from src.guard import check_sql, ensure_limit, extra_filters, qualify_tables
from src.harness.base import ToolContext, ToolResult
from src.harness.metrics import ERR_INVALID_CALL, ERR_TOOL_FAILED
from src.kb import KnowledgeBase, KnowledgeBaseError, MetricNotRecorded
from src.llm import LLMClient, build_llm, public_error_text
from src.models import Intent, MetricCard, QueryRecord, QueryResult
from src.partition import (
    GRAIN_LABELS,
    PartitionCheckUnavailable,
    PartitionNotReady,
    last_sub_period,
    previous_period,
    resolve_partition_multi,
    resolve_partition_or_raise,
    time_grain_sql,
)

logger = logging.getLogger(__name__)

# 问句里出现这些字，说明用户要的**就是减法口径**（净营收、扣掉退款）——
# 这时模型选"净"类卡片是对的，不要再去纠正它
_SUBTRACTION_MARKERS = ("净", "扣", "减", "去掉", "剔除", "刨", "不含", "排除", "除去")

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


def _recheck_metric_by_alias(card: MetricCard, question: str, kb: KnowledgeBase, note) -> MetricCard:
    """按**别名契约**复核模型选的指标，必要时纠正（并把纠正写进过程）。

    别名清单就是契约——[1] 步把别名喂给模型，就是为了让它把口语归一化到指标名。
    但模型偶尔会选错，而**错的答案是看着正常的**：实测「2026年每个月的总收入」
    同一句跑两次得到两个指标，一次 payment_amount（对）、一次 net_revenue（净营收，
    扣了退款）。后者数字合理、界面无异常，用户分不出答错了。

    判据（只在证据一边倒时才动手）：
      - 模型选的卡片在问句里**一个别名都没命中**
      - 问句里**没有**"净/扣/减"这类减法标记（否则模型选净类是对的）
      - 另一张卡片有别名命中 → 按契约纠正到它
    三条缺一条就不插手：宁可让用户看到模型的原选择，也不做半信半疑的改写。
    """
    text = (question or "").strip()
    if not text or kb.matches_any_alias(card, text):
        return card
    if any(marker in text for marker in _SUBTRACTION_MARKERS):
        return card
    hit = kb.match_by_alias_in_text(text)
    if hit is None or hit.metric == card.metric:
        return card
    note(
        "retrieve",
        f"模型选的是「{card.metric}」，但问句里命中的别名属于「{hit.metric}」，按别名契约纠正",
    )
    logger.info("按别名契约纠正指标 was=%s now=%s question=%r", card.metric, hit.metric, text[:60])
    return hit


def _resolve_followup_dimensions(
    intent: Intent,
    card: MetricCard,
    kb: KnowledgeBase,
    is_followup: bool,
    previous: Intent | None,
    note,
) -> retrieve.ResolvedDimensions:
    """追问时，继承来的维度可能在新指标上不存在。

    例：上一轮问"各产品的通话收入"（维度 app_name），这一句说"换成投放花费"——
    app_name 在投放表里没有。这种情况**丢掉该维度并明确告知**，而不是报错把用户挡在门外；
    但如果维度是用户这次明确说的，仍然严格校验（说明他真想要这个拆解）。

    时间粒度（按月/按天）不参与这套校验——它作用在分区列上，哪张卡片都能用。
    """
    try:
        return retrieve.resolve_dimensions(card, intent.dimensions, kb)
    except KnowledgeBaseError:
        if not is_followup or previous is None:
            raise
        # 只丢"继承来的业务维度"；时间粒度永远保留（它不需要卡片声明）
        inherited = [
            d
            for d in intent.dimensions
            if d in previous.dimensions and not retrieve.normalize_time_grain(d)
        ]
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
    # 归因时每次真实执行的查询一条记录（前端渲染成「类型 | 内容 | 影响」）。
    # 与 steps 平行而不是改 steps：`steps` 是 list[str]，既有测试按字符串断言它。
    queries: list[QueryRecord] = field(default_factory=list)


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
                "用户问某个指标「为什么跌 / 涨」「是什么原因」「分析一下」时**也用这个工具**——"
                "它会按卡片声明的维度逐期拆开、与对照期比较后给出结论。\n"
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


@dataclass(frozen=True)
class _QuerySpec:
    """一次「生成 → 校验 → 执行」的全部输入。

    归因要按维度×期次跑很多次查询，那几次必须和普通取数走**同一段护栏链**——
    两边各写一遍的话，以后加一类检查（或改一处口径注入）只会改到一边，
    而漏掉的那边照样跑得通、数字照样看着正常。
    """

    question: str
    ctx: retrieve.RetrievalContext
    intent: Intent
    card: MetricCard
    kb: KnowledgeBase
    llm: LLMClient
    datasource: DataSource
    partition_clause: str
    partition_key: str
    p_start: str
    p_end: str
    entity_filters: dict[str, str]
    dimensions: list[str]
    time_expressions: list[str]
    grain_aliases: list[str]
    allowed: list[str]
    row_limit: int
    attempt: int = 1
    error_feedback: str = ""
    approve: Approver | None = None
    note: Callable[[str, str], None] = _noop


@dataclass
class _Outcome:
    """一次「生成 → 校验 → 执行」的结果。

    `fatal` 非空 = 这条错误重试没有意义（拼装是确定性的、用户取消），
    直接把这句话给用户；否则带着 `error_feedback` 再试一次。
    """

    sql: str = ""
    df: Any = None
    error_feedback: str = ""
    fatal: str = ""


def _generate_guard_execute(spec: _QuerySpec) -> _Outcome:
    """跑一遍 [5][6][7]。**不重试**——重试循环留在调用方（`_run_impl` / 归因各自决定）。"""
    card = spec.card
    note = spec.note
    if card.is_multi_table:
        # 多表指标的 SQL 由代码按卡片的关联规则拼，不给模型插手的机会——
        # 关联键漏一个、左右表调个顺序，数字就虚高几倍而界面看不出来。
        # 所以这里没有"重试"：拼装是确定性的，重试只会得到同一条 SQL。
        grain = spec.ctx.time_grains[0] if spec.ctx.time_grains else None
        if grain:
            note(
                "generate",
                f"按指标卡片的关联规则拼装 SQL，并按 {GRAIN_LABELS.get(grain, grain)} 汇总…",
            )
        else:
            note("generate", "按指标卡片的关联规则拼装 SQL…")
        sql = multitable.build_sql(card, spec.partition_clause, spec.kb, time_grain=grain)
    else:
        note("generate", f"生成 SQL（第 {spec.attempt} 次）…")
        sql = generate.generate_sql(
            spec.question,
            spec.ctx,
            spec.intent,
            spec.partition_clause,
            spec.entity_filters,
            spec.row_limit,
            spec.llm,
            get_settings().model_sql,
            error_feedback=spec.error_feedback,
        )
    # 补全项目前缀：模型经常只写表名不写 sitindw.，在项目内跑能通，
    # 但用户拿这条 SQL 去 DataWorks 控制台复现就失败，也对不上知识库里的表名
    sql = qualify_tables(sql, project=PROJECT)
    verdict = check_sql(
        sql,
        spec.allowed,
        partition_key=spec.partition_key,
        # 卡片声明的口径过滤必须真的出现在 SQL 里——只写在 prompt 里挡不住漏写。
        # 多表卡片的过滤写在每个分量上，所以统一走 declared_filters 搬运一次。
        #
        # 实体过滤（用户指定的 app / 渠道）一并核对：它不是卡片口径，但同样是
        # "漏了就静默换了个数"——用户问"haven 的支付金额"而模型没锁 app，
        # 拿到的就是全平台的金额。
        required_filters=[
            *multitable.declared_filters(card, spec.partition_clause),
            *entity_filter_fragments(spec.entity_filters),
        ],
        # 时间粒度也必须真的落进 SQL：模型漏写、或自己换成 date_format，
        # 分出来的粒度就不是用户要的，而 SQL 照样跑得通、数字看着正常
        required_expressions=spec.time_expressions,
        # 代码算好的区间，用来核对 SQL 没把范围写飞（写 20200101 会扫两年）
        partition_range=(spec.p_start, spec.p_end),
    )
    if not verdict.ok:
        note("guard", f"护栏拦下：{verdict.reason}")
        logger.warning("SQL 校验未通过（第 %d 次）：%s", spec.attempt, verdict.reason)
        if card.is_multi_table:
            # 拼装是确定性的，重试没有意义——直接如实报错，别演三遍
            return _Outcome(
                sql=sql,
                fatal=(
                    f"按卡片拼出来的 SQL 没过护栏，这多半是卡片写错了：\n"
                    f"{verdict.reason}\n\n拼出来的 SQL：\n{sql}"
                ),
            )
        return _Outcome(sql=sql, error_feedback=f"SQL 校验未通过：{verdict.reason}")

    note("guard", "护栏校验通过")
    if spec.approve is not None and not spec.approve(sql):
        return _Outcome(sql=sql, fatal="已取消执行。")
    try:
        df = spec.datasource.execute(ensure_limit(sql, spec.row_limit, spec.partition_key))
        invented = _invented_measures(
            df, card, spec.dimensions, extra_allowed=spec.grain_aliases
        )
        if invented:
            # 用户一次问了多个指标时，模型会"顺手"把没有卡片的那个也算出来：
            # 「昨天各渠道的支付金额和付费率」→ 它可能用 count(distinct user_id)/count(1)
            # 自己拼一个付费率。表名合法、分区合法、口径过滤也都在，护栏拦不住，
            # 而那一列的口径是模型当场发明的——数字看着和其它列一模一样。
            # 喂回去让它删掉，而不是留着这一列进结果。
            note("guard", f"拦下模型自行发明的指标列：{'、'.join(invented)}")
            logger.warning("结果含未声明的度量列：%s", invented)
            return _Outcome(
                sql=sql,
                error_feedback=(
                    f"结果里多出了卡片没有定义的列：{'、'.join(invented)}。"
                    f"这个指标的 SQL 只能算出 {card.metric} 这一个度量列，"
                    f"不要用已知字段自己拼比率或汇总——那样算出来的数口径是编的。"
                    f"用户问的其它指标如果知识库里没有，删掉它，另行说明未录入"
                ),
            )
        return _Outcome(sql=sql, df=df)
    # 数据源会抛各种驱动异常，这里全接住——错误信息原样喂回去，不做摘要，
    # 行号、字段名、类型不一致都是修复线索
    except Exception as e:  # noqa: BLE001
        feedback = f"执行报错：{str(e)[:500]}"
        note("execute", f"执行失败：{str(e)[:120]}")
        logger.warning("SQL 执行失败（第 %d 次）：%s", spec.attempt, str(e)[:300])
        if card.is_multi_table:
            # 多表 SQL 是代码按卡片拼的，重试只会得到同一条——烧三次扫描量
            # 之后跟用户说"重试仍未成功，交给人工看一下"，把一个**卡片配置错误**
            # 说成了偶发故障。护栏那条分支早就这么短路了，这里补齐。
            return _Outcome(
                sql=sql,
                fatal=(
                    f"这张多表指标卡片的 SQL 执行失败（拼装是确定性的，重试没有意义）："
                    f"{feedback}\n\nSQL：\n{sql}"
                ),
            )
        return _Outcome(sql=sql, error_feedback=feedback)


def _grain_hint(previous: Intent | None, current: Intent) -> str:
    """上一轮（没有就看这一轮）看数据用的时间粒度，如 "month"。

    只在追问里继承：用户上一轮说「按月汇总」，这一轮问「分析下什么原因」时
    粒度就是月——归因据此把区间切成"最后一期 vs 前一期"。
    """
    for source in (previous, current):
        if source is None:
            continue
        for dimension in source.dimensions:
            grain = retrieve.normalize_time_grain(dimension)
            if grain:
                return grain
    return ""


def _slot_label(slot) -> str:
    """给人看的期间标签（意图解析出来的那一段）。"""
    if slot.is_range and slot.range_start and slot.range_end:
        if slot.range_start == slot.range_end:
            return slot.range_start
        return f"{slot.range_start} ~ {slot.range_end}"
    return slot.resolved


def _partition_label(p_start: str, p_end: str) -> tuple[str, int]:
    """**实际查的那几天**的可读区间 + 天数。

    标签必须从分区字面量来，不能从意图来：分区回退（T-1 数据没产出是常态）会把
    末端往前缩，只写意图里的区间就会出现"报告说查了 9/22~9/23、实际只查了 9/22"——
    数字和标签对不上，而用户在报告里找不到任何痕迹。

    带上天数是因为它是要读的：3 月 31 天对 2 月 28 天是日历事实，
    读者（和模型）得知道差值里有一部分不是业务造成的。
    """
    start = date(int(p_start[:4]), int(p_start[4:6]), int(p_start[6:8]))
    end = date(int(p_end[:4]), int(p_end[4:6]), int(p_end[6:8]))
    days = (end - start).days + 1
    shown = start.isoformat() if start == end else f"{start.isoformat()} ~ {end.isoformat()}"
    return f"{shown}（{days} 天）", days


def _run_attribution(
    *,
    question: str,
    card: MetricCard,
    intent: Intent,
    kb: KnowledgeBase,
    llm: LLMClient,
    datasource: DataSource,
    entity_filters: dict[str, str],
    time_slot,
    grain_hint: str,
    settings,
    steps: list[str],
    note: Callable[[str, str], None],
    approve: Approver | None,
    cancelled: Callable[[], bool],
) -> PipelineResult:
    """归因分支：按卡片声明的维度，逐期各查一次，由模型写报告。

    每一次查询都过 `_generate_guard_execute`（同一段护栏链，十二类检查一个不少）——
    归因不是"让模型自由探索数仓"，它只是把普通取数多做几遍、换个拆解维度。

    **只接单表卡片**：调用方已经把多表卡片挡在外面（它们没有 `entity_columns`，
    而且"区间总计"对比率类不是一个能直接查出来的数）。这里不再重复判断，
    免得留一段永远走不到、也永远测不到的分支。
    """
    partition_key = card.partition.key
    # 对照期怎么定：区间本身跨多个子期（「2026年」+ 按月）时，比的是**区间内最后两期**
    # （9月比8月）——那才是"就分析今年这几个月"；否则才拿整段比前一段。
    sub = last_sub_period(time_slot, grain_hint)
    current_slot = sub if sub is not None else time_slot
    if sub is not None:
        note(
            "attribution",
            f"按上一轮看的粒度（{GRAIN_LABELS.get(grain_hint, grain_hint)}）对比区间内最后两期",
        )

    # ---- 两期的分区：各解一次（每次分区检查都是一次真查询，不能放在循环里）----
    periods: dict[str, tuple[str, str, str]] = {}
    errors: dict[str, str] = {}
    labels = {"current": "本期", "baseline": "对照期"}
    for name, slot in (
        ("current", current_slot),
        ("baseline", previous_period(current_slot)),
    ):
        if slot is None:
            errors[name] = "算不出等长的对照区间"
            continue
        try:
            p_start, p_end, pnote = resolve_partition_or_raise(
                slot,
                card.source_table,
                datasource,
                partition_key=partition_key,
                fallback_days=settings.partition_fallback_days,
            )
        except (PartitionNotReady, PartitionCheckUnavailable) as e:
            errors[name] = str(e)
            continue
        clause = (
            f"{partition_key} = '{p_start}'"
            if p_start == p_end
            else f"{partition_key} >= '{p_start}' AND {partition_key} <= '{p_end}'"
        )
        periods[name] = (p_start, p_end, clause)
        if pnote:
            note("partition", f"{labels[name]}分区回退：{pnote}")

    if "current" not in periods:
        return PipelineResult(
            ok=False,
            question=question,
            message=errors.get("current", "本期数据不可用，归因做不了"),
            card=card,
            intent=intent,
            steps=steps,
        )

    allowed = kb.allowed_table_names()
    row_limit = settings.row_limit

    def run_query(request: attribution.QueryRequest) -> attribution.PeriodQuery:
        """一次归因查询。**任何异常都收敛成一条失败的记录**，不往上抛。

        provider 限流 / 超时、卡片写错、数据源驱动异常都可能发生，而它们都只该
        影响这一条：其余维度照常出结论，报告里如实写明哪一项没取到。
        让异常穿透的话，用户拿到的是"取数过程中出错"——已经查到的那几条也跟着没了。
        """
        try:
            return _one_query(request)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "归因查询失败 kind=%s period=%s err=%s",
                request.kind,
                request.period,
                str(e)[:300],
            )
            return attribution.PeriodQuery(ok=False, error=f"查询失败：{str(e)[:200]}")

    def _one_query(request: attribution.QueryRequest) -> attribution.PeriodQuery:
        period = periods.get(request.period)
        if period is None:
            return attribution.PeriodQuery(
                ok=False, error=errors.get(request.period, "该期数据不可用")
            )
        _p_start, _p_end, clause = period
        try:
            # 归因不按时间粒度分组（粒度由"哪一期"承担），所以 time_grains 恒为空；
            # 维度就是这一次要拆的那一个（总计那次是空列表，不带 GROUP BY）。
            dims = [request.dimension] if request.dimension else []
            ctx = retrieve.build_context(card, dims, kb)
        except Exception as e:  # noqa: BLE001 卡片写错时如实报错，别把整个归因炸掉
            return attribution.PeriodQuery(ok=False, error=str(e))
        sql = ""
        error_feedback = ""
        for attempt in range(1, settings.max_sql_retry + 1):
            if cancelled():
                return attribution.PeriodQuery(
                    ok=False, error="客户端已断开", sql=sql
                )
            outcome = _generate_guard_execute(
                _QuerySpec(
                    question=question,
                    ctx=ctx,
                    intent=intent,
                    card=card,
                    kb=kb,
                    llm=llm,
                    datasource=datasource,
                    partition_clause=clause,
                    partition_key=partition_key,
                    p_start=_p_start,
                    p_end=_p_end,
                    entity_filters=entity_filters,
                    dimensions=dims,
                    time_expressions=[],
                    grain_aliases=[],
                    allowed=allowed,
                    row_limit=row_limit,
                    attempt=attempt,
                    error_feedback=error_feedback,
                    approve=approve,
                    note=note,
                )
            )
            sql = outcome.sql
            if outcome.fatal:
                return attribution.PeriodQuery(ok=False, error=outcome.fatal, sql=sql)
            if outcome.df is not None:
                result = to_query_result(outcome.df, sql, ctx.table, clause)
                # 分组对不对，是归因特有的两种失败（模型会自作主张）：
                #   汇总查询多加了 GROUP BY → 拿到一堆行，两期对不齐
                #   拆分查询漏了 GROUP BY  → 拿不到"每个维度值各是多少"
                # 两种都**喂回去让它重写**，不在代码里硬凑：把多行加起来正是
                # 去重计数指标会算错的地方（各维度去重相加 ≠ 整体去重）。
                # 判据用"有没有标签列"而不是"行数>1"——某个维度只有一个取值时，
                # 合法的分组结果本来就只有一行。
                if request.dimension is None and result.row_count > 1:
                    error_feedback = (
                        f"这是一次**汇总**查询，要的是一个数，但结果有 {result.row_count} 行。"
                        f"去掉 GROUP BY，只留那一个聚合列。"
                        f"按维度拆解由代码另发查询，不要在这里分组。"
                    )
                    note("guard", f"汇总查询返回了 {result.row_count} 行，要求去掉分组")
                    continue
                if request.dimension is not None:
                    # **先按列名认**：`is_new_user` 这类维度的值是 0/1，
                    # 而"非数值列才是维度"那条启发式（`measure_and_label_columns`）
                    # 是给解读用的，拿它当"有没有分组"的判据会把数值型维度全判死。
                    # 知识库里 pay_uv / pay_count / refund_amount 都声明了 is_new_user，
                    # 那恰恰是"为什么跌"最该看的一维。
                    columns = [str(column).lower() for column in result.columns]
                    if (
                        request.dimension.lower() not in columns
                        and not interpret.measure_and_label_columns(result, card.metric)[1]
                    ):
                        error_feedback = (
                            f"这次要按 {request.dimension} 拆开，结果里却没有这一列。"
                            f"加上 GROUP BY {request.dimension}，并把它 SELECT 出来。"
                        )
                        note("guard", "拆分查询没有按维度分组，要求补上")
                        continue
                # 「影响」列：这次 SQL 有没有多出卡片没声明的过滤。
                # 归因的结论建立在跨期对比上，一次口径漂移会让"谁贡献最大"整体失效，
                # 而用户完全看不出来——所以这里必须逐条记下来。
                extra = extra_filters(
                    sql,
                    partition_key=partition_key,
                    required_filters=multitable.declared_filters(card, clause),
                    entity_filters=entity_filter_fragments(entity_filters),
                )
                impact = (
                    "口径过滤完整"
                    if not extra
                    else f"注：SQL 多加了 {'、'.join(extra)}，口径比卡片声明的窄"
                )
                # 截断：维度拆解被截断最危险——少了几个维度值，分项就加不到总数，
                # 而模型很可能把差额写成"其余可忽略"。模型自己写的 LIMIT 也算
                # （`ensure_limit` 还没生效，所以这里看到的就是它写的那一个）。
                model_limit = re.search(r"\blimit\s+(\d+)", sql, re.IGNORECASE)
                truncated = result.row_count >= row_limit or bool(model_limit)
                if model_limit:
                    impact += f"；注：SQL 自己带了 LIMIT {model_limit.group(1)}，结果可能不全"
                if result.row_count >= row_limit:
                    impact += f"；注：结果顶到行数上限 {row_limit}，可能不全"
                return attribution.PeriodQuery(
                    ok=True,
                    sql=sql,
                    impact=impact,
                    columns=result.columns,
                    rows=result.rows,
                    row_count=result.row_count,
                    truncated=truncated,
                )
            error_feedback = outcome.error_feedback
        return attribution.PeriodQuery(
            ok=False,
            error=f"重试 {settings.max_sql_retry} 次仍未成功：{error_feedback}",
            sql=sql,
        )

    # 标签一律从**实际解析出来的分区**生成（回退之后的值），不从意图生成——
    # 否则报告自述的区间和真正查的区间会对不上，而正文里看不出任何痕迹。
    spans = {name: _partition_label(p_start, p_end) for name, (p_start, p_end, _c) in periods.items()}
    baseline_slot = previous_period(current_slot)
    current_label = spans["current"][0]
    baseline_label = (
        spans["baseline"][0]
        if "baseline" in spans
        else (_slot_label(baseline_slot) if baseline_slot else "（算不出对照区间）")
    )
    outcome = attribution.run(
        question=question,
        card=card,
        premise=intent.premise,
        entity_filters=entity_filters,
        current_label=current_label,
        baseline_label=baseline_label,
        current_days=spans["current"][1],
        baseline_days=spans.get("baseline", ("", None))[1],
        run_query=run_query,
        llm=llm,
        model=settings.model_interpret or settings.model_sql,
        max_queries=settings.attribution_max_queries,
        deadline_seconds=settings.attribution_deadline_seconds,
        note=note,
        cancelled=cancelled,
    )
    return PipelineResult(
        ok=outcome.ok,
        question=question,
        message=outcome.message,
        card=card,
        intent=intent,
        queries=outcome.records,
        steps=steps,
    )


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
            # 归因类问题（"分析下什么原因"）压根没说指标时，给一句**能照着说的话**。
            # 以前这里只有取数版的引导，而归因的上下文完全不同——用户上一轮刚看过
            # 一组数，问"什么原因"，引导他还得说一遍指标名是多余的。
            message = (
                "你想分析哪个指标的变化？可以说「9月通话收入为什么跌」这样，"
                "我会按这张卡片声明的维度逐期拆开、和对照期比一比。"
                if intent.attribution
                else "没听出你要查哪个指标。可以说「查一下 sitin 昨天的通话收入」这样。"
            )
            return _result(
                ok=False,
                question=question,
                message=message,
                intent=intent,
                steps=steps,
                conversation_id=conversation.id if conversation else "",
            )
        if not is_followup:
            note("parse", f"想查的指标：{intent.metric}")

        # ---- [2] 指标定位 + 上下文组装 ----
        card = retrieve.locate_metric(intent.metric, kb)
        # 别名契约复核：模型偶尔会把「总收入」选成「净营收」——那个数看着完全正常，
        # 用户分不出来。证据一边倒时才纠正，并写进过程里（可审计）
        card = _recheck_metric_by_alias(card, question, kb, note)
        # **纠正要写回意图**：下一轮追问继承的是 `Turn.intent`，而 `Turn.metric`
        # 用的是 `card.metric`——只改卡片不改意图的话，两者会不一致，用户接着问
        # 「分析下什么原因」时继承到的是**没纠正的那个指标**。
        # 实测症状：第一轮把「总收入」选成 net_revenue 又被纠正成 payment_amount，
        # 第二轮继承了 net_revenue——而它是多表卡片、没有可拆维度，归因直接被拒，
        # 用户看到的是一句"这次没做归因"。
        if card.metric and card.metric != intent.metric:
            intent.metric = card.metric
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
            source_note = " + ".join(card.tables)
            # 用户要按月/按年时：求和类卡片可以在代码拼出来的 SQL 外面再汇总一层
            # （月度比率 = sum(分子)/sum(分母)，这才是对的）；去重计数类不行——
            # 把"每天的去重人数"加总毫无意义，那种情况明确说不支持。
            grains = [
                grain
                for grain in (retrieve.normalize_time_grain(d) for d in intent.dimensions)
                if grain
            ]
            if grains:
                reason = multitable.unsupported_grain_reason(card)
                if reason:
                    return _result(
                        ok=False,
                        question=question,
                        message=reason,
                        card=card,
                        intent=intent,
                        steps=steps,
                    )
            ctx = retrieve.build_multi_context(card, kb, time_grains=grains)
        else:
            resolved = _resolve_followup_dimensions(intent, card, kb, is_followup, previous, note)
            dimensions = resolved.columns
            ctx = retrieve.build_context(card, dimensions, kb, time_grains=resolved.time_grains)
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
        # 时间换算提到归因分支之前：它是纯计算，而归因要拿它算对照区间。
        time_slot = resolve_time_safe(intent, card, today)
        resolved_time = time_slot.resolved
        partition_key = card.partition.key

        # ---- [4.5] 归因：问"为什么变"时，按卡片声明的维度逐期拆 ----
        # 只有声明了可拆维度的卡片能做。`entity_columns` 为空的多表卡片做不了——
        # 它的 SQL 本来就是每天一行、指标是比率，"区间总计"不是一个能直接查出来的数；
        # 而"退回按天拆"会让两期的天对不齐（本期 9/24 对对照期 8/24 没有可比性）。
        # **做不了的时候不能装作做了**：如实说明，然后照常把趋势给出来。
        attribution_notice = ""
        if intent.attribution:
            splittable = [
                c for c in card.entity_columns if c.name not in entity_filters
            ]
            if card.is_multi_table or not splittable:
                reason = (
                    "它是多表指标，卡片没有声明可拆的业务维度"
                    if card.is_multi_table
                    else "卡片没有声明可拆的维度（entity_columns 为空）"
                )
                attribution_notice = (
                    f"\n\n（这次没做归因：{reason}。"
                    f"要按产品 / 渠道拆原因的话，需要先在 knowledge/metrics 里"
                    f"给「{card.qualified}」加 entity_columns——下面先给你它的趋势）"
                )
                note("attribution", "卡片没有可拆维度，改为给趋势")
            else:
                outcome = _run_attribution(
                    question=question,
                    card=card,
                    intent=intent,
                    kb=kb,
                    llm=llm,
                    datasource=datasource,
                    entity_filters=entity_filters,
                    time_slot=time_slot,
                    # 上一轮是**按什么粒度看的**（「按月汇总」→ month）。
                    # 归因的对照期跟着它走：用户看了「2026年每个月」再问"为什么"，
                    # 要比的是 9月比8月，不是 2026 年比 2025 年（那是同比，另一件事）。
                    grain_hint=_grain_hint(previous, intent),
                    settings=settings,
                    steps=steps,
                    note=note,
                    approve=approve,
                    cancelled=cancelled,
                )
                outcome.is_followup = is_followup
                outcome.resolved_time = resolved_time
                outcome.conversation_id = conversation.id if conversation else ""
                return outcome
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
        except (PartitionNotReady, PartitionCheckUnavailable) as e:
            # 「没产出」和「查不出来」都对用户如实说，但**不能混成一句**：
            # 前者等一等就有，后者等多久都没有，得让人去看权限/表名/网络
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
        # 时间粒度（按月/按年…）的表达式由代码算好，交给模型照抄、护栏再核对一遍。
        # 单表才算：多表的粒度由关联规则决定（上面已经拦掉了）。
        time_expressions = [
            time_grain_sql(grain, partition_key)[0] for grain in ctx.time_grains
        ]
        # 粒度列的别名也是代码造的：按天时它的值就是 pt（一串数字），
        # 不排除掉会被"发明指标"那道检查误伤
        grain_aliases = [time_grain_sql(grain, partition_key)[1] for grain in ctx.time_grains]
        if ctx.time_grains:
            labels = "、".join(GRAIN_LABELS.get(grain, grain) for grain in ctx.time_grains)
            note("retrieve", f"按 {labels} 汇总：分组表达式 {'、'.join(time_expressions)}")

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
            outcome = _generate_guard_execute(
                _QuerySpec(
                    question=question,
                    ctx=ctx,
                    intent=intent,
                    card=card,
                    kb=kb,
                    llm=llm,
                    datasource=datasource,
                    partition_clause=partition_clause,
                    partition_key=partition_key,
                    p_start=p_start,
                    p_end=p_end,
                    entity_filters=entity_filters,
                    dimensions=dimensions,
                    time_expressions=time_expressions,
                    grain_aliases=grain_aliases,
                    allowed=allowed,
                    row_limit=row_limit,
                    attempt=attempt,
                    error_feedback=error_feedback,
                    approve=approve,
                    note=note,
                )
            )
            sql = outcome.sql
            if outcome.fatal:
                return _result(
                    ok=False,
                    question=question,
                    message=outcome.fatal,
                    sql=sql,
                    card=card,
                    intent=intent,
                    steps=steps,
                )
            if outcome.df is not None:
                df = outcome.df
                break
            error_feedback = outcome.error_feedback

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
        # 行数顶到上限就是"可能还有、但没取回来"：`truncated` 这个字段一直没人写，
        # 于是用户（和解读模型）都把截断后的结果当全量看。宁可说清楚。
        if result.row_count >= settings.row_limit:
            result.truncated = True
            note("execute", f"结果达到行数上限 {settings.row_limit}，只取了前 {settings.row_limit} 行")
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
        if partition_note:
            answer += f"；{partition_note}"
        if result.truncated:
            # 截断必须写在数字旁边：不写的话，"合计"看起来是全量合计
            answer += (
                f"；结果达到行数上限 {settings.row_limit} 行，只取了前 {settings.row_limit} 行，"
                f"下面的合计不是全量——需要全量请加过滤条件缩小范围"
            )
        answer += "）"
        if attribution_notice:
            answer += attribution_notice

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


def _invented_measures(
    df, card: MetricCard, dimensions: list[str], extra_allowed: list[str] | None = None
) -> list[str]:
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

    `extra_allowed` 是代码自己造出来的列（时间粒度的别名，如 `stat_date`）。
    按天粒度时它的值就是 `pt`——一串数字，会被当成数值列，不排除掉就误伤了。
    """
    declared = {card.metric.lower(), card.partition.key.lower()}
    declared |= {str(dimension).lower() for dimension in dimensions}
    declared |= {column.name.lower() for column in card.entity_columns}
    declared |= {component.key.lower() for component in card.components}
    declared |= {str(name).lower() for name in (extra_allowed or [])}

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
