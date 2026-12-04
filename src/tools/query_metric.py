"""取数工具：自然语言 → SQL → 数字 → 图表。

**这个工具内部是固定路径，不是自由循环。**

为什么这件事重要：护栏、分区存在性检查、口径强制注入、实体字典查表、图表数据点数
校验——这些是**约束**，不是**能力**。约束必须在代码里强制执行，不能让模型选择要不要做。
把护栏做成一个模型可以跳过的工具，等于把安全检查降级成建议；而取数系统最危险、
最难发现的失败恰恰是"跑通了但数不对"（口径漂移、范围漂移），用户看不出来。

所以工具对外只有一个入口「查这个问题」，对内走完 8 步，中间没有模型插手的余地：

    [1] 意图解析      自然语言 → 槽位，已确认条件直接进入第 2 步
    [2] 指标定位      代码 → 当前模式的指标定义
    [3] 实体解析      代码 → 只查字典，查不到就报错
    [4] 时间换算      代码 → 分区字面量 + 存在性检查
    [5] 准备 SQL      编译受限查询参数或拼装多表 SQL，旧知识库单表入口由 LLM 写 SQL
    [6] 护栏校验      代码 → 十二类静态检查
    [7] 执行          代码 → 数据源
    [8] 呈现          解读 + 图表

唯一的循环嵌在 [5][6][7]：`生成 → 校验 → 失败带错误重来`，硬上限 max_sql_retry 次。
错误信息原样回灌下一轮 prompt——这是循环真正产生价值的地方。
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import re
import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src import attribution, generate, interpret, multitable, notify, parse, retrieve
from src import chart as chart_mod
from src.budgeted_llm import ModelCallCancelled, ModelDeadlineExceeded, with_budget
from src.catalog import KnowledgeBaseError, MetricCatalog, MetricNotRecorded, name_boundary_re, normalize_name
from src.config import OUTPUT_DIR, get_settings
from src.conversation import Conversation
from src.datasource import BudgetedDataSource, DataSource, QueryCancelled, build_datasource, to_query_result
from src.entity import filter_fragments as entity_filter_fragments
from src.entity import resolve_entity
from src.guard import (
    OB_MEASURE, check_sql, ensure_limit, extra_filters, extract_tables, mask_literals, mentions_where_filter,
    qualify_tables,
)
from src.guard import required_filter_fragments as card_filter_fragments
from src.harness.base import ToolContext, ToolResult
from src.harness.metrics import (
    ERR_INVALID_CALL,
    ERR_TOOL_FAILED,
    M_ATTRIBUTION_RECORDS,
    M_ATTRIBUTION_ROWS,
    M_ATTRIBUTION_SLICES,
)
from src.kb import KnowledgeBase
from src.llm import LLMClient, build_llm, public_error_text
from src.models import (
    EntityColumn, Intent, MetricCard, QueryConditions, QueryPlan, QueryRecord, QueryResult, TimeSlot,
)
from src.partition import (
    GRAIN_LABELS,
    PartitionCheckUnavailable,
    PartitionNotReady,
    resolve_partition_multi,
    resolve_partition_or_raise,
    time_grain_sql,
)
from src.query_compile import compile_sql

logger = logging.getLogger(__name__)

# 问句里出现这些字，说明用户要的**就是减法口径**（净营收、扣掉退款）——
# 这时模型选"净"类卡片是对的，不要再去纠正它
_SUBTRACTION_MARKERS = ("净", "扣", "减", "去掉", "剔除", "刨", "不含", "排除", "除去")

#: 并列枚举的连接词。只有两个**独立指标**之间出现它，才说明用户一次要多个指标。
_PARALLEL_WORDS = re.compile(r"(?:和|与|及|以及|、|跟|同|还有|并且|同时)")

#: 「只看 / 仅 iOS」这类**明确的平台限定**。普通「按平台看」只是分组，不在这里。
_PLATFORM_FOCUS = re.compile(
    r"只看|仅看|只要|只统计|仅统计|只查|仅查|只留|仅留|只限|仅限|限定(?:为|在|于)?|"
    r"(?<!不)仅(?=\s*(?:平台\s*(?:为|是)?\s*)?(?:ios|android|苹果|安卓))",
    re.IGNORECASE,
)
_PLATFORM_TOKEN = re.compile(r"ios|android|苹果(?:端)?|安卓(?:端)?", re.IGNORECASE)
_PLATFORM_VALUE = {
    "ios": "ios", "android": "android",
    "苹果": "ios", "苹果端": "ios", "安卓": "android", "安卓端": "android",
}
_PLATFORM_FILLER = ("限定为", "限定在", "平台", "为", "是", "在", "于", "端", "的")
_PLATFORM_CONNECTORS = ("以及", "和", "与", "及", "或", "、", "/", ",", "，")


def _metrics_in_text(question: str, kb: MetricCatalog) -> tuple[str, list[tuple[int, int, MetricCard]]]:
    """原话里命中的指标卡，**按最长别名优先且互不重叠**。

    「净营收」「通话收入」这类长别名会先占住位置，短别名（「营收」「收入」）不再
    重复命中——否则一句单指标问题会被误判成两个指标。返回 (归一化文本, 命中列表)。
    """
    haystack = normalize_name(question)
    matches: list[tuple[int, int, int, MetricCard]] = []
    for card in kb.cards:
        for alias in [card.metric, *card.aliases]:
            needle = normalize_name(alias)
            if not needle:
                continue
            for found in name_boundary_re(needle).finditer(haystack):
                matches.append((found.end() - found.start(), found.start(), found.end(), card))
    matches.sort(key=lambda item: (-item[0], item[1]))
    occupied: list[tuple[int, int]] = []
    chosen: list[tuple[int, int, MetricCard]] = []
    for _length, start, end, card in matches:
        if any(start < other_end and end > other_start for other_start, other_end in occupied):
            continue
        occupied.append((start, end))
        chosen.append((start, end, card))
    chosen.sort(key=lambda item: item[0])
    hits: list[tuple[int, int, MetricCard]] = []
    seen: set[str] = set()
    for start, end, card in chosen:
        if card.metric in seen:
            continue
        seen.add(card.metric)
        hits.append((start, end, card))
    return haystack, hits


def _parallel_metrics(question: str, kb: MetricCatalog) -> list[MetricCard]:
    """明确并列要求多个**独立指标**时，返回识别到的卡片；否则空列表。

    只看原话 + 当前模式的卡片/别名：用户说「支付金额和退款金额分别是多少」时，
    执行链路一次只能交付一个指标，必须在执行前说清并列出识别到的指标。
    """
    haystack, hits = _metrics_in_text(question, kb)
    if len(hits) < 2:
        return []
    involved: list[MetricCard] = []
    for (_start, end, card), (next_start, _next_end, next_card) in itertools.pairwise(hits):
        gap = haystack[end:next_start]
        if len(gap) > 24 or re.search(r"[。；;！!？?]", gap):
            continue
        if not _PARALLEL_WORDS.search(gap):
            continue
        for item in (card, next_card):
            if item not in involved:
                involved.append(item)
    return involved


def _platform_values_after(text: str) -> list[str]:
    """从「只看」之后读平台取值（`平台为ios和安卓` / `iOS的支付金额`）。"""
    values: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char.isspace() or char in "：:":
            index += 1
            continue
        if char in "。.；;！!？?":
            break
        moved = False
        for word in _PLATFORM_FILLER:
            if text.startswith(word, index):
                index += len(word)
                moved = True
                break
        if moved:
            continue
        token = _PLATFORM_TOKEN.match(text, index)
        if token is not None:
            values.append(_PLATFORM_VALUE[token.group(0).lower()])
            index = token.end()
            continue
        for word in _PLATFORM_CONNECTORS:
            if text.startswith(word, index):
                index += len(word)
                moved = True
                break
        if moved:
            continue
        break
    return values


def _platform_field(card: MetricCard, kb: MetricCatalog) -> tuple[str, set[str]] | None:
    """当前卡片/表声明的平台字段及取值。没有平台字段返回 None。"""
    for column in card.entity_columns:
        text = f"{column.name} {column.desc} {' '.join(map(str, column.values))}".lower()
        if column.name.lower() in ("platform", "os") or "平台" in text:
            allowed = {str(value).strip().lower() for value in column.values}
            if not allowed:
                allowed = {token for token in ("ios", "android") if token in text}
            return column.name, allowed
    if card.is_multi_table:
        return None
    try:
        schema = kb.table(card.source_table)
    except KnowledgeBaseError:
        return None
    for column in schema.columns:
        text = f"{column.name} {column.comment}".lower()
        if column.name.lower() in ("platform", "os") or "平台" in text:
            allowed = {token for token in ("ios", "android") if token in text}
            return column.name, allowed
    return None


def _platform_requirement(
    question: str, card: MetricCard, kb: MetricCatalog
) -> tuple[tuple[str, list[str]] | None, str]:
    """原话明确「只看 iOS / 仅安卓」时，返回 (平台字段, 取值)；无法确认时返回原因。

    普通「按平台看」不触发（那只是分组）；模型既没写进筛选、计划又为空时，
    代码不能静默查所有平台。
    """
    values: list[str] = []
    for match in _PLATFORM_FOCUS.finditer(question or ""):
        values.extend(_platform_values_after((question or "")[match.end() :]))
    if not values:
        return None, ""
    values = list(dict.fromkeys(values))
    field = _platform_field(card, kb)
    if field is None:
        return None, (
            f"你明确要求只看「{'、'.join(values)}」，但指标「{card.metric}」没有声明可用的"
            f"平台字段，无法确认这个筛选；请去掉平台限定，或换一个带平台维度的指标。"
        )
    column, allowed = field
    if not allowed:
        return None, (
            f"指标「{card.metric}」的平台字段没有声明取值，无法确认"
            f"「只看{'、'.join(values)}」是否成立；请先让口径 owner 补全平台取值。"
        )
    unsupported = [value for value in values if value not in allowed]
    if unsupported:
        return None, (
            f"指标「{card.metric}」的平台字段只声明了「{'、'.join(sorted(allowed))}」，"
            f"无法按「只看{'、'.join(unsupported)}」筛选；请确认平台取值后重试。"
        )
    return (column, values), ""


def _dimension_mentioned(question: str, hint: str, card: MetricCard) -> bool:
    """这个分组维度在原话/卡片声明里有没有依据（排名对象与分组一致性核对用）。

    模型会把与排名对象无关的分组也填进 `dimensions`（「前2名产品」却给「渠道」）。
    先按用户原话找；模型若填的是字段名，再用卡片声明的字段名 / 同义词 / 描述首段
    复核。返回 False 表示原话没有任何依据，可以按误填处理。
    """
    text = (question or "").lower()
    if not text:
        return False
    candidates = [hint]
    column = next(
        (c for c in card.entity_columns if c.name.lower() == (hint or "").strip().lower()),
        None,
    )
    if column is not None:
        candidates.extend([column.name, *column.synonyms])
        if column.desc:
            candidates.append(column.desc.split("：", 1)[0])
    for term in candidates:
        term = (term or "").strip().lower()
        if not term:
            continue
        if re.fullmatch(r"[a-z0-9_]+", term):
            if name_boundary_re(term).search(text):
                return True
        elif term in text:
            return True
    return False


def _rank_sql_problem(sql: str, required: int, measure_name: str, descending: bool) -> str:
    """旧入口的 SQL 是否兑现了「前 N 名」：LIMIT N + 按**指标**指定方向排序。"""
    masked = mask_literals(sql)
    limit = re.search(r"\blimit\s+(\d+)", masked, re.IGNORECASE)
    if limit is None:
        return (
            f"原话要求「前 {required} 名」，SQL 里没有 LIMIT {required}；"
            f"请按指标{'降序' if descending else '升序'}排列并限制 {required} 行"
        )
    if int(limit.group(1)) != required:
        return (
            f"原话要求「前 {required} 名」，SQL 的 LIMIT 却是 {limit.group(1)}；"
            f"请把 LIMIT 改成 {required}"
        )
    order = re.search(
        r"\border\s+by\b(.*?)(?:\blimit\b|;|$)", masked, re.IGNORECASE | re.DOTALL
    )
    direction = "desc" if descending else "asc"
    label = "降序" if descending else "升序"
    if order is None or not re.search(rf"\b{direction}\b", order.group(1), re.IGNORECASE):
        return (
            f"原话要求「前 {required} 名」，SQL 必须按指标{label}"
            f"（ORDER BY … {direction.upper()}）；请补上排序"
        )
    if measure_name and not name_boundary_re(measure_name).search(order.group(1).lower()):
        return (
            f"原话要求「前 {required} 名」，SQL 的 ORDER BY 必须按指标列 "
            f"「{measure_name}」{label}，不能按维度或时间排序"
        )
    return ""


def _rank_group_problem(sql: str, rank_column: str, card: MetricCard) -> str:
    """旧入口的 SQL 分组是否与**单一排名对象**一致。

    「前2名产品」只能按产品分组。SQL 里多出一个业务分组（模型的误填，例如渠道）时，
    `GROUP BY channel, app_name` 取到的是组合排名的前 2 行——数字看着正常，却不是
    用户要的产品前 2 名。这是 O5 在旧入口上的同一种错数，必须在执行前拦下。
    """
    masked = mask_literals(sql)
    group = re.search(
        r"\bgroup\s+by\b(.*?)(?:\bhaving\b|\border\s+by\b|\blimit\b|;|$)",
        masked, re.IGNORECASE | re.DOTALL,
    )
    if group is None or not name_boundary_re(rank_column).search(group.group(1).lower()):
        return (
            f"原话的排名对象是「{rank_column}」，SQL 必须按这一列分组排名；"
            f"请补上 GROUP BY {rank_column}"
        )
    others = [
        column.name for column in card.entity_columns
        if column.name != rank_column
        and name_boundary_re(column.name).search(group.group(1).lower())
    ]
    if others:
        return (
            f"原话的排名对象只有一个（{rank_column}），SQL 却还按 "
            f"{'、'.join(others)} 分组；组合分组取到的「前 N 名」不是该对象的排名，"
            f"请只按 {rank_column} 分组"
        )
    return ""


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

    产物页现在是**要凭证**的（`/output/{name}` 走 `require_token`，见 `src/web.py`）。
    随机后缀仍然留着：文件名的主体是 md5(问题) 的前 12 位——只要猜到（或者听人说过）
    别人问的是哪句话，就能把 URL 和那个人对上号，而 URL 会被贴进聊天、进浏览器历史、
    进反代的 access log。多一道"猜不到"没有坏处。

    指纹仍然有用：排查时一眼能看出两份产物是同一个问题。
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


def _recheck_metric_by_alias(card: MetricCard, question: str, kb: MetricCatalog, note) -> MetricCard:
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


def _reuses_account_level(conversation: Conversation) -> bool:
    for turn in reversed(conversation.turns):
        if turn.metric not in {"ug_spend", "ug_roas"}:
            continue
        sqls = [turn.sql, *(
            query["sql"] for query in turn.queries
            if isinstance(query, dict) and query.get("ok") and isinstance(query.get("sql"), str)
        )]
        if any(mentions_where_filter(sql, "level = 'account'") for sql in sqls if sql):
            return True
        if turn.ok and any(sqls):
            return False
    return False


def _resolve_followup_dimensions(
    intent: Intent,
    card: MetricCard,
    kb: MetricCatalog,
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
    # **这一轮的产物是数据，不是回答**：归因轮次里工具只回数据，
    # 报告由模型在循环末尾写（照思语）。工具据此把 is_final 置 False，
    # 循环就不会拿这堆表当最终回答。
    data_only: bool = False
    # 这一次查询的口径影响（"口径过滤完整" / "SQL 多加了 X，口径比卡片声明的窄"）。
    # 归因轮次会把它累积成「归因查询的 SQL」那块对账区。
    impact: str = ""
    # 这一次切片按哪些**列名**（`app_name` 这种，不是「产品名称」那种用户词）
    # 拆的，空列表表示这是一条总计序列。归因轮次靠它算出"卡片声明的维度里
    # 还有哪几个没查过"——那个事实要摆给模型看（见 `attribution.build_material`）。
    dimensions: list[str] = field(default_factory=list)
    # **这一条产物出自归因分支**（不管成没成）。`_run_impl` 在调用点统一置位。
    # 和 `data_only` 的分工：那个说的是"成功、且 message 是给模型的数据"，
    # 这个说的是"走了归因那条路"——失败时 `data_only` 是 False，但这一轮的
    # 查询记录照样要进对账区。
    attribution: bool = False
    conditions: QueryConditions | None = None
    #: 这条产物就是给用户的**最终答复**，快路径不要把它交回循环。
    #: 用于"执行前就拒绝"的澄清（并列指标 / 平台条件矛盾 / 排名无法兑现）：
    #: 它们没有卡片、没有 SQL，但也不该被当成"没定位到卡片"再让循环重问一遍。
    final_answer: bool = False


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
                "但那一轮它返回的是**数据**（按期分的序列，外加这张卡片能按哪些维度拆），"
                "报告由你写：先看数，不够就换个切片再问一次（「9月各产品的通话订单数」那样），"
                "够了再按工具给你的模板写。\n"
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
        try:
            result = self._run(
                question,
                attribution_mode=bool(ctx.attribution_mode),
                loop_driven=bool(ctx.loop_driven),
                # 这一轮的墙钟截止时刻。往下透传到 `datasource.execute`——一次 MC 查询
                # 能阻塞到 900 秒，而循环的 max_seconds（默认 300）只在两次 think
                # 之间检查，不传下去预算就是句空话。
                deadline=float(getattr(ctx, "deadline", 0.0) or 0.0),
                # 本轮已经查过哪些切片。跟 `attribution_mode` 一样从 `ctx` 里取出来
                # 往下传——材料要据此算出"卡片声明的维度里还有哪几个没查过"。
                attribution_slices=[list(s) for s in ctx.metrics.get("attribution_slices", [])],
                llm=ctx.llm,
                kb=ctx.kb.snapshot() if ctx.kb is not None else None,
                datasource=ctx.datasource,
                emit=ctx.emit,
                approve=ctx.approve,
                today=ctx.today,
                output_dir=ctx.output_dir,
                conversation=ctx.conversation,
                is_cancelled=ctx.cancelled,
                conditions=ctx.conditions,
                structured=ctx.structured,
                # Web/CLI 的首步理解已经解析过这一句：只在本轮问句（去掉首尾空白后）
                # 相同时复用。归因轮里模型拆的切片问句、模型改写过的问句都不能吃这份槽位。
                pre_intent=(
                    ctx.parsed_intent
                    if (ctx.parsed_question or "").strip() == question
                    else None
                ),
                pre_is_followup=ctx.parsed_is_followup,
            )
        except KnowledgeBaseError as error:
            result = PipelineResult(ok=False, question=question, message=str(error))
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
        # 归因轮次会调好几次（每次一个切片），而循环只把**最后一次**的产物留在 payload 里。
        # 所以把每次的查询记录**累积**在这个轮次级的桶里——「归因查询的 SQL」那块
        # 对账区要看到整轮的每一条，只看到最后一条等于没有。
        #
        # **失败的切片也要记**：前面两条真金白银扫过、最后一条被拒时，如果只把桶挂在
        # 成功的结果上，`raw` 会落到那条失败产物上、桶是空的——用户重开会话会发现
        # 整轮的凭据全没了。而"有一条没成"恰恰是最该被看见的那半。
        if result.attribution and (result.sql or not result.ok):
            bucket = ctx.metrics.setdefault(M_ATTRIBUTION_RECORDS, [])
            bucket.append(
                QueryRecord(
                    kind=_slice_kind(result),
                    content=question,
                    impact=result.impact,
                    sql=result.sql,
                    ok=result.ok,
                    error="" if result.ok else result.message[:300],
                )
            )
            # 桶是**轮次级**的，谁最后收尾谁把它挂上去（见 `agent.ask`）：
            # 挂在这里的话，`raw` 落到某条更早的产物上就会漏掉后面那条失败记录。
        # 归因轮次的切片账本：**成功**的那几次按什么拆了。
        # 材料里要摆出"卡片声明的维度里还有哪几个没查过"这个事实——模型实测会
        # 一个维度都不查就写「当前数据无法完成维度拆解」，光靠提示词叮嘱拦不住。
        # 只记成功的：失败那次没拿到数，它必须继续留在"还没查"里。
        if result.data_only and result.ok:
            ctx.metrics.setdefault(M_ATTRIBUTION_SLICES, []).append(list(result.dimensions))
        # 归因轮次的**数值账本**：报告里的数字要能在这份集合里找到出处。
        # 归因那条路的报告连数字都由模型写，是全系统唯一数字化不保真的产物——
        # 把每次切片查到的值攒起来，交给循环做一次确定性核对（`report_check`）。
        # 失败或者非归因的切片不进账本：它们的结果不在材料里，模型也不该引用。
        if result.data_only and result.ok and result.result is not None:
            # **归因轮次的数值账本**：报告里的数字要能在这份集合里找到出处。
            # 存的是整张结果表（不是扁平的值列表）——因为"允许出现的数"不只包含原始
            # 单元格，还包含**在这张表上做的合法聚合**（7 天累计、某产品全周期合计、
            # 日均…）。只给扁平值的话，模型正常做的加总会被报成可疑（实测一次
            # 报告里 6 个数字被误报），而误报会让这条提示彻底失效。
            measure_index, _ = interpret.measure_and_label_columns(
                result.result, result.card.metric if result.card else ""
            )
            ctx.metrics.setdefault(M_ATTRIBUTION_ROWS, []).append(
                {
                    "rows": [list(row) for row in result.result.rows],
                    "measure_index": -1 if measure_index is None else measure_index,
                }
            )
            # 这张卡片**能拆哪些维度**。循环末尾要用它做报告体检：
            # 报告写了「维度拆解」却一个维度都没查时，把"能拆什么"一并告诉用户，
            # 否则那句提示就只是指责，没给出下一步。
            if result.card is not None:
                ctx.metrics.setdefault(
                    "attribution_menu", [c.name for c in result.card.entity_columns]
                )
        return ToolResult(
            ok=result.ok,
            message=result.message,
            data={"sql": result.sql, "row_count": result.result.row_count if result.result else 0},
            raw=result,
            error_type="" if result.ok else ERR_TOOL_FAILED,
            # 成功时这个 message 就是完整回答（数字 + 口径），直接交付，不让模型复述。
            # 例外是归因轮次（`data_only`）：那时 message 是**数据**，
            # 报告由模型写，所以不能当终局。
            is_final=result.ok and not result.data_only,
        )

    def _run(
        self,
        question: str,
        *,
        llm: LLMClient | None = None,
        kb: MetricCatalog | None = None,
        datasource: DataSource | None = None,
        emit: Emitter | None = None,
        approve: Approver | None = None,
        today: date | None = None,
        output_dir: Path | None = None,
        conversation: Conversation | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        attribution_mode: bool = False,
        attribution_slices: list[list[str]] | None = None,
        loop_driven: bool = False,
        deadline: float = 0.0,
        conditions: QueryConditions | None = None,
        structured: bool = False,
        pre_intent: Intent | None = None,
        pre_is_followup: bool = False,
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
            attribution_mode=attribution_mode,
            attribution_slices=attribution_slices,
            loop_driven=loop_driven,
            deadline=deadline,
            conditions=conditions,
            structured=structured,
            pre_intent=pre_intent,
            pre_is_followup=pre_is_followup,
        )
        if result.intent and result.card and not result.attribution:
            result.conditions = QueryConditions.from_intent(result.intent)
        # **这一条产物是不是"归因轮里的查询"，在这里一处标完。**
        # 判据是三个来源取或——少任何一个都会漏掉一条边：
        #   - `_run_impl` 置的（`is_attribution_round`）：确认进了归因分支的那条；
        #   - 轮次标志 `attribution_mode`：循环判定这一轮是归因轮；
        #   - `intent.attribution`：**早于归因分支返回**的那些路径。维度白名单校验
        #     在 [2] 指标定位就跑了，比归因分支还早——那条"不支持按 X 拆"的失败记录
        #     同样要进对账区（"有一条没成"正是用户最该看见的半）。
        result.attribution = bool(
            result.attribution
            or attribution_mode
            or (result.intent is not None and result.intent.attribution)
        )
        if conversation is not None:
            result.conversation_id = conversation.id
            # **工具不再写会话轮次。** 工具在一轮里可能被调用多次（归因切片、
            # 模型先查一次又换个口径再查），中间步骤不是用户看到的最终回答；
            # 在这里写会留下多条半成品，下一轮的 `last_intent()` 也会读到
            # 一条不该继承的伪上下文。轮次统一由最终答复边界生成：
            # `agent.ask`（网页 / CLI）与 `pipeline.run`（飞书直连）。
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
    kb: MetricCatalog
    llm: LLMClient
    datasource: DataSource
    partition_clause: str
    partition_key: str
    p_start: str
    p_end: str
    entity_filters: dict[str, str | list[str]]
    dimensions: list[str]
    time_expressions: list[str]
    grain_aliases: list[str]
    allowed: list[str]
    row_limit: int
    # 归因切片：SQL 由代码按卡片声明拼好，不需要模型生成。
    # 空串表示"没拼出来"，退回让模型生成——能力不降级，只是多花一次 LLM 调用。
    slice_sql: str = ""
    attempt: int = 1
    error_feedback: str = ""
    approve: Approver | None = None
    note: Callable[[str, str], None] = _noop
    # 用户离开的判据，一路透传到 `datasource.execute`——查询是**飞行中**最长的一段
    # （默认超时 900 秒），不把它接进去的话，"取消"要等查询自己跑完才生效，
    # 那段时间扫描量照计。
    is_cancelled: Callable[[], bool] | None = None
    # 这一轮的墙钟截止时刻（`time.monotonic()`；0 = 不限）。执行层用它压 MC 侧超时。
    deadline: float = 0.0
    structured: bool = False
    previous_plan: QueryPlan | None = None
    # 原话里明确的平台限定（列名, 取值）与排名 N。模型漏掉时要由代码补进
    # 受限参数或核对旧入口的 SQL（见 `_platform_requirement` / `_rank_sql_problem`）。
    required_platform: tuple[str, list[str]] | None = None
    required_rank: int | None = None
    # None = 未明确方向，沿用普通 Top N 的降序；False = 用户明确升序/最低。
    required_rank_descending: bool | None = None
    # 原话点名的排名对象解析出的列；旧入口用它核对 SQL 的分组是否与排名对象一致。
    required_rank_column: str = ""
    clear_rank: bool = False


@dataclass
class _Outcome:
    """一次「生成 → 校验 → 执行」的结果。

    `fatal` 非空 = 这条错误重试没有意义（拼装是确定性的、用户取消），
    直接把这句话给用户；否则带着 `error_feedback` 再试一次。

    `written_limit` 是**模型自己写的**、且比 `row_limit` 小的那个 LIMIT。
    必须在补兜底 LIMIT 之前取出来：`ensure_limit` 一跑，SQL 里就多出一条（或被改小的）
    LIMIT，之后再也分不清"模型有意写窄"和"我们补的兜底"——而归因那条路要靠它提醒
    "序列可能不全"。
    """

    sql: str = ""
    df: Any = None
    error_feedback: str = ""
    fatal: str = ""
    written_limit: int | None = None


def _written_limit(sql: str, row_limit: int) -> int | None:
    """SQL 自己写的、且**小于** `row_limit` 的 LIMIT。没有（或写着更大的）返回 None。

    比 `row_limit` 大的不算：那种情况 `ensure_limit` 会把它钳到 `row_limit`，
    结果同样会顶到上限、走"行数上限"那条提示。

    **没有 GROUP BY 的聚合查询不算**：`select sum(amount) … limit 1` 最多返回一行，
    LIMIT 根本截不断它。以前这里一律返回，于是条件面板上「前 1 条」就会给聚合结果
    挂一句"只取了前 1 行，下面的合计可能不是全量"——数字是全量的，提示是假的。
    （本仓库的 SQL 都由编译器产出：没有维度就没有 GROUP BY，也就只有一行。）
    """
    masked = mask_literals(sql)
    match = re.search(r"\blimit\s+(\d+)", masked, re.IGNORECASE)
    if not match or int(match.group(1)) >= row_limit:
        return None
    if not re.search(r"\bgroup\s+by\b", masked, re.IGNORECASE):
        return None
    return int(match.group(1))


#: 判"筛选有没有落实"时要忽略的词：SQL 结构词 + 聚合函数名 + 类型名。
#: 不忽略它们的话，`select ... from ... where` 这些本身就会被当成"新增的列"，
#: 检查永远不会触发（第一版就是这么写的，测出来恒过）。
_SQL_NOISE = frozenset({
    "select", "from", "where", "group", "by", "order", "having", "limit", "offset",
    "and", "or", "not", "as", "on", "join", "left", "right", "inner", "outer", "full",
    "case", "when", "then", "else", "end", "is", "in", "like", "between", "distinct",
    "asc", "desc", "nullif", "coalesce", "ifnull", "nvl", "if", "cast", "try_cast",
    "sum", "count", "avg", "min", "max", "round", "floor", "ceil", "abs", "substr",
    "substring", "concat", "lower", "upper", "length", "date", "datetime", "timestamp",
    "int", "bigint", "double", "float", "decimal", "string", "boolean", "true", "false",
})


#: 比较类运算符。**"列名出现"和"列被拿来比"是两件事**：`app_name` 作为投影或
#: `group by` 出现很常见，只有出现在比较里才说明"这个列上加了条件"。
_COMPARISON = r"(?:=|<>|!=|<=|>=|<|>|\bin\b|\bnot\s+in\b|\bbetween\b|\blike\b|\bis\b)"


def _compared_columns(masked: str, candidates: set[str]) -> set[str]:
    """候选列里，**真正被拿来比较**的那些。

    用来认出"把筛选写进度量"的写法：`sum(if(is_new_user = 1, amount, 0))`。
    只按列名是否出现判断是不行的——`app_name` 作为 `group by` 的投影也会出现，
    那样"按维度拆 + 漏筛"就永远拦不住。
    """
    found: set[str] = set()
    for name in candidates:
        if re.search(rf"\b{re.escape(name)}\b\s*{_COMPARISON}", masked):
            found.add(name)
    return found


def _unapplied_extra_filters(sql: str, spec: _QuerySpec) -> list[str]:
    """原话里有额外筛选，但生成的 SQL 一条都没落实——这是**静默换口径**。

    知识库模式不给模型结构化筛选，只把「本轮额外筛选」拼进提示词。模型漏写时
    SQL 语法正确、数字看着正常，只是少了个条件：用户问"新用户的支付金额"，
    拿到的是全量。护栏（`check_sql`）只核对分区、卡片口径过滤和实体过滤，
    覆盖不到这类自由文本筛选。

    判据是**"有没有某一个列被加上条件"**，分两条路：

    1. **谓词**（WHERE / HAVING）里出现固定口径之外的条件 → 已落实；
    2. **条件聚合**里被比较的列（`sum(if(is_new_user = 1, …))`）→ 已落实。

    谓词复用 extra_filters 的归一化与认领：表别名不是条件，同一列的新增约束仍是筛选。
    条件聚合则排除分区、固定口径、实体和度量本身使用的列，避免把原口径误认成新增筛选。

    两条路都走不通才拦下。宁可放过"加了但加错"，也不误拦"确实加了"——
    误拦会让正常查询反复重试三轮，最后给用户一句失败。
    """
    phrases = [
        str(item) for item in (getattr(spec.intent, "filters", None) or []) if str(item).strip()
    ]
    if not phrases:
        return []
    required = multitable.declared_filters(spec.card, spec.partition_clause)
    if extra_filters(
        sql, partition_key=spec.partition_key, required_filters=required,
        entity_filters=entity_filter_fragments(spec.entity_filters), strip_qualifier=True,
    ):
        return []
    masked = mask_literals(sql).lower()

    baseline = {str(spec.partition_key).lower()}
    for fragment in required:
        baseline.update(re.findall(r"[a-z_][a-z0-9_]*", mask_literals(str(fragment)).lower()))
    baseline.update(str(column).lower() for column in spec.entity_filters)

    # 度量表达式自己的列不参与"条件聚合"的判断：`withdraw_auto_approve_rate` 的
    # `if(decision = 'APPROVE', …)` 就是口径本身，不是模型加的筛选。
    measure_columns = set(
        re.findall(r"[a-z_][a-z0-9_]*", mask_literals(spec.card.compute.expression).lower())
    )
    tables = {
        part
        for table in spec.card.tables
        for part in str(table).replace("`", "").lower().split(".")
    }
    candidates = (
        set(re.findall(r"[a-z_][a-z0-9_]*", masked))
        - baseline
        - measure_columns
        - tables
        - _SQL_NOISE
    )
    if _compared_columns(masked, candidates):
        return []
    return phrases


def _generate_guard_execute(spec: _QuerySpec) -> _Outcome:
    """跑一遍 [5][6][7]。**不重试**——重试循环留在调用方（`_run_impl` / 归因各自决定）。"""
    card = spec.card
    note = spec.note
    structured = spec.kb.mode != "knowledge" or getattr(spec, "structured", False)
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
    elif spec.slice_sql:
        # 归因切片的形状是完全确定的（卡片声明的口径 × 时间粒度 × 维度），
        # 由代码拼：模型少一次写 SQL 的机会，就少一处"WHERE 多一句、聚合换个写法"
        # 的静默改口径；顺带省掉每个切片约一次 LLM 调用。
        note("generate", "按指标卡片生成 SQL…")
        sql = spec.slice_sql
    elif structured:
        note("generate", "按已确认的指标与查询参数编译 SQL…")
        try:
            sql = compile_sql(
                spec.question, spec.ctx, spec.intent, spec.partition_clause, spec.entity_filters,
                spec.row_limit, spec.llm, get_settings().model_sql, error_feedback=spec.error_feedback,
                table=spec.kb.table(spec.ctx.table),
                previous_plan=spec.previous_plan,
                required_platform=spec.required_platform,
                required_rank=spec.required_rank,
                required_rank_descending=spec.required_rank_descending,
                clear_rank=spec.clear_rank,
            )
        except ValueError as error:
            if spec.intent.plan is not None:
                return _Outcome(fatal=f"查询条件无法执行：{error}")
            # 参数是模型填的，把具体原因带回去重试；重试仍失败再如实报给用户。
            # 直接抛出去会让一次可修正的参数错误变成整轮失败。
            return _Outcome(error_feedback=str(error))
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
    # 知识库白名单只说明表存在；本次指标的来源还必须与卡片一致，且不能偷换项目。
    sources = {
        (table if "." in table else f"{PROJECT}.{table}").replace("`", "").lower()
        for table in card.tables
    }
    unexpected = [table for table in extract_tables(sql) if table.replace("`", "").lower() not in sources]
    if unexpected:
        reason = (
            f"指标「{card.qualified}」只能读取卡片声明的来源表 {'、'.join(card.tables)}，"
            f"SQL 却引用了 {'、'.join(unexpected)}。请按卡片来源重写，不能替换表或项目"
        )
        note("guard", reason)
        return _Outcome(sql=sql, error_feedback=reason)
    # **原话里的排名必须在真正执行的 SQL 上兑现**：代码编译的那条已经由受限参数
    # 保证；旧入口由模型直接写 SQL，漏写 LIMIT 或写成另一个 N 时不能把全量/错误
    # 排名当成用户答案。返回给模型重写，重试仍失败就如实报错（不执行全量）。
    if spec.required_rank is not None:
        rank_problem = _rank_sql_problem(
            sql, spec.required_rank, card.metric,
            True if spec.required_rank_descending is None else spec.required_rank_descending,
        )
        if rank_problem:
            note("guard", f"排名条件未兑现：{rank_problem}")
            return _Outcome(sql=sql, error_feedback=rank_problem)
        if spec.required_rank_column:
            group_problem = _rank_group_problem(sql, spec.required_rank_column, card)
            if group_problem:
                note("guard", f"排名分组与排名对象不一致：{group_problem}")
                return _Outcome(sql=sql, error_feedback=group_problem)
    # 模型**自己写的** LIMIT 要在补兜底之前取出来（见 `_Outcome.written_limit` 的说明）
    written_limit = _written_limit(sql, spec.row_limit)
    # LIMIT 兜底放在**校验之前**：护栏必须校验"真正要执行的那一条"。
    # 以前它在校验之后（`execute(ensure_limit(sql, ...))`），于是"校验的字符串 ≠ 执行的字符串"
    # ——一个隐形的后置改写通道。目前它只动 LIMIT，风险低，但这条不变量一旦破了，
    # 以后任何后置改写都会绕过护栏而没人发现。
    sql = ensure_limit(sql, spec.row_limit, spec.partition_key)
    # 所有单表查询都严格校验；多表分量的过滤各不相同，使用专门的拼装校验。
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
            # 「只看 iOS」是用户明确条件，不是卡片口径：模型/编译结果都必须真的
            # 落到 WHERE 里，不能静默改回全平台。
            *(
                entity_filter_fragments(
                    {spec.required_platform[0]: spec.required_platform[1]}
                )
                if spec.required_platform else []
            ),
        ],
        # 度量表达式也必须对上：`sum(amount)` 被写成 `sum(amount)*100`、`sum(distinct amount)`、
        # `count(amount)`、换个字段，别名却还叫 payment_amount——**这是此前完全没有的一层**，
        # 而它产出的正是"跑通了、数看着正常、口径是编的"那类错数。
        # 多表卡片的投影是代码按分量重写的（`t1.refund / t1.payment AS ratio`），与
        # `compute.expression` 不同形，对它核会误拦，所以跳过。
        required_measure="" if card.is_multi_table else card.compute.expression,
        # 时间粒度也必须真的落进 SQL：模型漏写、或自己换成 date_format，
        # 分出来的粒度就不是用户要的，而 SQL 照样跑得通、数字看着正常
        required_expressions=spec.time_expressions,
        # 代码算好的区间，用来核对 SQL 没把范围写飞（写 20200101 会扫两年）
        partition_range=(spec.p_start, spec.p_end),
        provenance="assembled" if card.is_multi_table else "model",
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

    if card.blocked_filters and not structured and not card.is_multi_table:
        extra = extra_filters(
            sql, partition_key=spec.partition_key,
            required_filters=multitable.declared_filters(card, spec.partition_clause),
            strip_qualifier=True,
        )
        text = mask_literals(" ".join(extra)).replace("`", "").lower()
        for name, reason in card.blocked_filters.items():
            if name_boundary_re(name).search(text):
                return _Outcome(fatal=reason)

    # 只有旧入口的单表 SQL 由模型直接写，需要额外核对原话中的筛选。
    if structured or card.is_multi_table:
        miss: list[str] = []
    else:
        miss = _unapplied_extra_filters(sql, spec)
    if miss:
        reason = (
            f"原话里的额外筛选（{'、'.join(miss)}）没有出现在 SQL 条件里——"
            f"这样算出来的是没筛过的口径。请把这些条件写进 WHERE；"
            f"如果确实无法表达，就如实说明做不到，不要丢掉条件"
        )
        note("guard", "拦下：额外筛选没有落实到 SQL")
        return _Outcome(sql=sql, error_feedback=reason)
    note("guard", "护栏校验通过")
    if spec.approve is not None and not spec.approve(sql):
        return _Outcome(sql=sql, fatal="已取消执行。")
    try:
        # LIMIT 在校验之前就加好了（见上），这里直接执行**刚校验过的那一条**——
        # "校验的字符串 == 执行的字符串"是一条应该被保住的不变量。
        df = spec.datasource.execute(
            sql, is_cancelled=spec.is_cancelled, deadline=spec.deadline
        )
        invented = _invented_measures(
            df,
            card,
            spec.dimensions,
            extra_allowed=spec.grain_aliases,
            # 度量表达式这一层刚刚核对过，才敢相信"只有一个不明数值列 = 卡片那个度量换了别名"
            measure_verified=OB_MEASURE in verdict.satisfied,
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
                    f"                    用户问的其它指标如果知识库里没有，删掉它，另行说明未录入"
                ),
            )
        return _Outcome(sql=sql, df=df, written_limit=written_limit)
    except (QueryCancelled, ModelCallCancelled) as e:
        # 人已经走了。**不能当成执行失败**：那样会带着同一份参数再提交一次查询，
        # 刚停掉的实例白停，扫描量再计一遍——正是"取消"要避免的事。直接终止这一轮。
        return _Outcome(sql=sql, fatal=str(e))
    except TimeoutError as e:
        # 查询超时也**不该重试**：`datasource` 那边已经把 MC 侧的实例停掉了，
        # 同一份参数重跑还是要等满 `odps_query_timeout_seconds`（默认 900 秒），
        # 三次就是 45 分钟——而循环的墙钟预算只在两次 think 之间检查，
        # **拦不住工具内部这个重试循环**。
        return _Outcome(
            sql=sql,
            fatal=(
                f"{public_error_text(e)}。本次查询不再重试，已通知执行层取消。"
                f"把时间范围缩小一点，或者换一个更窄的拆解维度再试"
            ),
        )
    # 数据源会抛各种驱动异常，这里全接住——**对外与回灌模型都用净化后的文本**。
    # 原始驱动的 endpoint / token 只进服务端日志；错误类型、错误码和原因保留，
    # 它们才是修复线索。重试循环拿到的也是这段已处理文本，不会把内部地址带进
    # SSE、历史或飞书群。
    except Exception as e:  # noqa: BLE001
        detail = public_error_text(e, 500)
        feedback = f"执行报错：{detail}"
        note("execute", f"执行失败：{public_error_text(e, 120)}")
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


def _slot_days(slot) -> int:
    if slot.is_range and slot.range_start and slot.range_end:
        return (
            date.fromisoformat(slot.range_end) - date.fromisoformat(slot.range_start)
        ).days + 1
    return 1


#: 每种粒度大约多少天，用来判"这个区间装得下两期吗"
_GRAIN_DAYS = {"day": 1, "week": 7, "month": 28, "quarter": 91, "year": 365}


def _date_anchored_card(card) -> bool:
    """卡片的固定过滤里有 `{date}`：口径按**某一天**锚定，跨天没有意义。

    多表卡片的过滤写在**每个分量**上（`components[].filters`），只查
    `required_filters` 会漏掉它们——跨天查询照样会执行，每一期却都拿同一个
    锚定日期去算，序列是同一个数的 N 份拷贝。
    """
    filters = list(card.required_filters)
    filters.extend(item for component in card.components for item in component.filters)
    return any("{date" in str(item) for item in filters)


def _date_anchored_message(card, *, attribution: bool) -> str:
    tail = (
        "序列没有意义——这个指标只能一天一天地问，做不了跨期归因。"
        if attribution
        else "结果不是区间内的汇总——这个指标只能一天一天地问，请把日期改成单天。"
    )
    return (
        f"「{card.qualified}」的口径是**按某一天**锚定的（过滤条件里有 `{{date}}`），"
        f"跨多天时每一期都会拿同一个日期去算，{tail}"
    )


def _rolling_window_message(card) -> str:
    return (
        f"「{card.qualified}」的底表是**滚动窗口**口径（每个分区存的是截至当天的一段窗口，"
        f"相邻分区大面积重叠），跨多天求和会把同一批明细重复计入，结果没有含义——"
        f"请按天分组问（「每天的…」），或一次只问一天。"
    )


#: 只有「按天分组」能安全地看滚动窗口卡片：每行是当天那个分区的值，逐日可比。
def _daily_series_only(grains: list[str]) -> bool:
    return bool(grains) and all(grain == "day" for grain in grains)


def _attribution_grain(slot, grain_hint: str) -> str:
    """归因按什么粒度看序列。

    **上一轮的粒度只在区间确实装得下两期以上时才用**：上一轮「按月汇总」看的是
    2026 全年（装得下 9 个月）✓；这一问换成 6 天，再按月分组就只有一行——
    序列退化成单点，模型什么也比不了，而且**不会报错**（它只是没东西可比）。
    实测踩到过：6 天的区间顶着「按月」，报告只能写"无法比较"。

    没给粒度、或粒度不合适时按区间长度推荐——这条规则照思语的粒度 agent
    （`dashboard_data_analysis_granularity_agent.py:65-70`）：范围越大、粒度越粗。
    """
    days = _slot_days(slot)
    if grain_hint and days >= 2 * _GRAIN_DAYS.get(grain_hint, 10**9):
        return grain_hint
    if days <= 31:
        return "day"
    if days <= 90:
        return "week"
    return "month"


#: 序列至少给这么多期，模型才有东西可比
_MIN_SERIES_BUCKETS = 7


def _widen_for_series(slot, grain: str):
    """窗口在该粒度下不足两期时，往前扩到至少有 `_MIN_SERIES_BUCKETS` 期。

    「昨天订单为什么跌」——最常见的归因问法——按天分桶只有**一行**：序列退化成
    单点，模型什么也比不了，而且**不会报错**（它只会写"数据不足以判断"）。
    思语那条路上模型会自己多取几天，这里一次性把窗口给够。

    只往前扩，不动末端：用户问的那一期必须完整地留在窗口里。
    """
    days = _slot_days(slot)
    per_bucket = _GRAIN_DAYS.get(grain, 1)
    buckets = max(1, days // per_bucket)
    if buckets >= 2:
        return slot, ""
    if not (slot.is_range and slot.range_end):
        end = date.fromisoformat(slot.resolved)
    else:
        end = date.fromisoformat(slot.range_end)
    start = end - timedelta(days=_MIN_SERIES_BUCKETS * per_bucket - 1)
    widened = TimeSlot(
        expr=slot.expr,
        resolved=end.isoformat(),
        is_range=True,
        range_start=start.isoformat(),
        range_end=end.isoformat(),
        # **`note` 要跟着走**：它是"这段时间被代码改过"的说明（换过周期、推断过跨年），
        # 会串进回答正文和图表页。新建 TimeSlot 时不带上，那句说明就在这条路上静默消失。
        # 今天走不到（扩窗只在窗口 ≤1 天时触发，而带 note 的两种区间都 ≥2 天），
        # 但少写这一行就是给以后埋雷。
        note=slot.note,
    )
    return widened, (
        f"你问的这一段在按{GRAIN_LABELS.get(grain, grain)}看时只有一期，没有可比对象——"
        f"序列往前取到了 {start.isoformat()}，让这几期能互相比较"
    )


def _build_query_sql(
    *,
    card: MetricCard,
    dimensions: list[str],
    time_expressions: list[str],
    grain_aliases: list[str],
    clause: str,
    entity_filters: dict[str, str | list[str]],
) -> str:
    """按卡片声明拼归因切片 SQL；不支持的形态返回空串。

    切片的形状是**完全确定**的：卡片写好的口径表达式，按「时间粒度 × 维度」分组。
    让模型写这一段是白担一份风险——`WHERE` 里多一句、聚合换个写法，口径就悄悄变了
    而界面上完全看不出来——顺带白花一次 LLM 调用（实测每个切片约 1 秒）。
    这和多表卡片那条路（`multitable.build_sql`）是同一个理由：**能由代码确定的，
    不交给模型**。

    三个谓词全部来自卡片或代码，没有一个字是模型写的：
      分区区间（代码算的）+ 卡片声明的口径过滤 + 用户指定的实体过滤
    所以它比模型写的更容易过护栏，也更容易被核对。

    拼不出来（多表卡片、口径表达式缺失、没有源表）就返回空串——**退回让模型生成，
    能力不降级**。护栏仍然照跑：这条 SQL 和模型写的走同一段校验。
    """
    if card.is_multi_table or not card.source_table:
        return ""
    measure = (card.compute.expression or "").strip()
    if not measure:
        return ""
    wheres = [clause]
    # 卡片里写的是「SQL 片段（一句人话说明）」，剥掉说明才是能进 WHERE 的表达式
    wheres.extend(card_filter_fragments(multitable.declared_filters(card, clause)) or [])
    wheres.extend(entity_filter_fragments(entity_filters))
    alias = re.search(r'\s+AS\s+([`"\w]+)\s*$', measure, re.IGNORECASE)
    measure_name = alias.group(1) if alias else card.metric
    if not alias:
        measure = f"{measure} AS {card.metric}"
    dimension_expressions = {
        column.name: column.expression for column in card.entity_columns if column.expression
    }
    # 计算维度要按表达式分组，但仍用维度名做结果列别名——对账区和图表按名字认。
    select_dimensions = [
        f"{dimension_expressions[dimension]} AS {dimension}"
        if dimension in dimension_expressions else dimension
        for dimension in dimensions
    ]
    group_dimensions = [dimension_expressions.get(dimension, dimension) for dimension in dimensions]
    selects = [
        *(f"{expr} AS {alias}" for expr, alias in zip(time_expressions, grain_aliases, strict=True)),
        *select_dimensions, measure,
    ]
    groups = [*time_expressions, *group_dimensions]
    # 按（期，维度）排序：一个 14 天 × 7 维的切片是 98 行，按时序读才看得懂
    order = (
        [*grain_aliases, *dimensions] if grain_aliases else ([f"{measure_name} DESC"] if dimensions else [])
    )
    wheres = [
        f"({part})" if re.search(r"\bor\b", mask_literals(part), re.IGNORECASE) else part
        for part in wheres
    ]
    sql = (
        f"SELECT {', '.join(selects)}\n"
        f"FROM {card.source_table}\n"
        f"WHERE {' AND '.join(wheres)}"
    )
    if groups:
        sql += f"\nGROUP BY {', '.join(groups)}"
    if order:
        sql += f"\nORDER BY {', '.join(order)}"
    return sql


def _missing_group_columns(
    columns: list[str], dimensions: list[str], grain_aliases: list[str],
    partition_key: str, has_time_grain: bool,
) -> list[str]:
    """结果里必须出现的分组列。

    时间粒度会把分区列聚合掉（`pt` → `stat_month`），所以有粒度时不再要求裸
    分区列；否则多表指标的 join key（也是 pt）会被误判成缺列。
    """
    required = [*grain_aliases]
    required.extend(
        name for name in dimensions
        if not (has_time_grain and name.lower() == partition_key.lower())
    )
    return [name for name in required if name and name.lower() not in columns]


def _slice_kind(result: PipelineResult) -> str:
    """这条产物是「按期序列」还是「维度拆解」——对账区第一列，用户要靠它认。

    成功的切片看结果列数最准（有维度值时列数 ≥ 3）。**失败的那条没有结果**，
    只能退回问句里要的维度——不然"试着按用户等级拆、被拒了"会被标成「按期序列」，
    而它明明是一次维度拆解的尝试。时间粒度（按月/按天）不算业务维度。
    """
    if result.data_only and result.result and len(result.result.columns) > 2:
        return "维度拆解"
    if not result.ok and result.intent:
        asked = [d for d in result.intent.dimensions if not retrieve.normalize_time_grain(d)]
        if asked:
            return "维度拆解"
    return "按期序列"


def _usable_dimensions(card: MetricCard, entity_filters: dict[str, str | list[str]]) -> list[EntityColumn]:
    """这张卡片还能按哪些维度拆。

    被实体钉住的那一维要排掉：用户已经限定了 app_name=haven，再按它拆只有一行。
    菜单文案和「还有哪几个没查过」都从这里出，免得两处口径漂移。
    """
    return [
        c for c in card.entity_columns
        if c.name not in entity_filters
        or (isinstance(entity_filters[c.name], list) and len(entity_filters[c.name]) > 1)
    ]


def _dimension_menu(card: MetricCard, entity_filters: dict[str, str | list[str]]) -> str:
    """这张卡片还能按什么拆（照思语先给看板列表、再让模型挑着取数）。"""
    usable = _usable_dimensions(card, entity_filters)
    if not usable:
        return "（这张卡片没有声明可拆的维度）"
    return "、".join(f"{c.name}（{c.desc}）" if c.desc else c.name for c in usable)


def _run_attribution(
    *,
    question: str,
    card: MetricCard,
    intent: Intent,
    kb: MetricCatalog,
    llm: LLMClient,
    datasource: DataSource,
    entity_filters: dict[str, str | list[str]],
    time_slot,
    grain_hint: str,
    settings,
    steps: list[str],
    note: Callable[[str, str], None],
    approve: Approver | None,
    cancelled: Callable[[], bool],
    queried_slices: list[list[str]],
    deadline: float = 0.0,
) -> PipelineResult:
    """归因轮次里跑**一条**查询，把数据交给模型。

    **照思语的做法**：工具回数据，**模型自己决定还查什么、最后写报告**。
    所以这里不预设"要拆哪些维度"——只跑模型这次问的那一个切片（问句里说"按产品拆"
    就按产品拆，没说就是一条总计序列），再把三样东西一并交回去：

    - 这次的数（含每期的天数）
    - **这张卡片还能按什么拆**（照思语先给看板列表、再让你挑着取数）
    - 报告模板与过滤透明度提醒（只在第一次调用时附，免得每轮重复几千字）

    每一次查询都过 `_generate_guard_execute`（十二类护栏一个不少）——
    模型决定的是"查哪个切片"，不是"怎么写 SQL"。

    **只接单表卡片**：多表卡片没有 `entity_columns`，调用方已经挡住了。
    """
    partition_key = card.partition.key
    grain = _attribution_grain(time_slot, grain_hint)
    grain_label = GRAIN_LABELS.get(grain, grain)
    time_slot, widen_note = _widen_for_series(time_slot, grain)

    try:
        p_start, p_end, pnote = resolve_partition_or_raise(
            time_slot,
            card.source_table,
            datasource,
            partition_key=partition_key,
            fallback_days=settings.partition_fallback_days,
            # **这一处也要传。** 普通单表那条路（另一个调用点）传了、多表那几张表
            # 也传了，只有归因这条路漏着——而它每次切片都要检查一次分区。
            # `datasource.partition_exists` 里专门写了"取消检查放在每次网络往返之前"，
            # 用户在归因轮关掉页面之后，这一串往返仍会跑完。
            is_cancelled=cancelled,
            deadline=deadline,
        )
    except (PartitionNotReady, PartitionCheckUnavailable, QueryCancelled) as e:
        return PipelineResult(
            ok=False, question=question, message=str(e), card=card, intent=intent, steps=steps
        )
    clause = (
        f"{partition_key} = '{p_start}'"
        if p_start == p_end
        else f"{partition_key} >= '{p_start}' AND {partition_key} <= '{p_end}'"
    )
    window_label, _ = _partition_label(p_start, p_end)
    if pnote:
        # 前缀按事实说：`pnote` 现在也会承载**跨年推断**那类说明（不只是回退），
        # 一律写"分区回退"会把日志里的因果说错。
        note("partition", f"时间说明：{pnote}")
    if widen_note:
        note("attribution", widen_note)

    # 模型这次要的切片：问句里明确说"按 X 拆"才分组，否则给一条总计序列。
    # 维度仍受卡片声明的白名单约束（`resolve_dimensions` 会拒掉没声明的维度）。
    menu = _dimension_menu(card, entity_filters)
    try:
        dimensions = retrieve.resolve_dimensions(card, intent.dimensions, kb).columns
        ctx = retrieve.build_context(card, dimensions, kb, time_grains=[grain])
    except KnowledgeBaseError as e:
        # 维度没声明过：如实说，并把它**能**按什么拆告诉模型，让它换一个再问
        return PipelineResult(
            ok=False,
            question=question,
            message=f"{e}\n\n这张卡片可以按这些维度拆：{menu}",
            card=card,
            intent=intent,
            steps=steps,
        )
    time_expr, grain_alias = time_grain_sql(grain, partition_key)

    sql = ""
    error_feedback = ""
    result = None
    written_limit: int | None = None
    allowed = kb.allowed_table_names()
    # 切片的 SQL 先由代码按卡片声明拼。拼不出来是空串，
    # 那就和以前一样让模型写——能力不降级。
    slice_sql = _build_query_sql(
        card=card,
        dimensions=dimensions,
        time_expressions=[time_expr],
        grain_aliases=[grain_alias],
        clause=clause,
        entity_filters=entity_filters,
    )
    for attempt in range(1, settings.max_sql_retry + 1):
        if cancelled():
            return PipelineResult(
                ok=False,
                question=question,
                message="已取消（客户端断开连接）。",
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
                partition_clause=clause,
                partition_key=partition_key,
                p_start=p_start,
                p_end=p_end,
                entity_filters=entity_filters,
                dimensions=dimensions,
                time_expressions=[time_expr],
                grain_aliases=[grain_alias],
                allowed=allowed,
                row_limit=settings.row_limit,
                slice_sql=slice_sql,
                attempt=attempt,
                error_feedback=error_feedback,
                approve=approve,
                note=note,
                deadline=deadline,
                is_cancelled=cancelled,
            )
        )
        sql = outcome.sql
        if outcome.fatal:
            # **`sql=outcome.sql` 不能漏**：漏了的话 `--dry-run`（它靠"永远拒绝的
            # approver"实现）在归因类问题上不打印 SQL——而 dry-run 的全部价值就是
            # 让人先看一眼要跑什么。姊妹分支 `_run_impl` 一直是对的，只有这里漏了。
            return PipelineResult(
                ok=False, question=question, message=outcome.fatal,
                sql=outcome.sql, card=card, intent=intent, steps=steps,
            )
        if outcome.df is None:
            error_feedback = outcome.error_feedback
            # 拼出来的没成（没过护栏 / 跑不通）：拼装器在这张卡片的形状上支持不全。
            # 退回让模型写一遍——宁可慢一点，也不能因为拼装器覆盖不到就答不了。
            if slice_sql:
                note("generate", "拼装的切片 SQL 没成，这一轮改由模型生成")
                logger.warning(
                    "切片拼装未通过，退回模型生成 card=%s reason=%s",
                    card.metric,
                    (outcome.error_feedback or outcome.fatal or "")[:200],
                )
                slice_sql = ""
            continue
        candidate = to_query_result(outcome.df, sql, ctx.table, clause)
        # 分组列按列名认（不靠"非数值列"那条启发式——is_new_user 这类维度的值是 0/1）
        columns = [str(c).lower() for c in candidate.columns]
        missing = _missing_group_columns(
            columns, dimensions, [grain_alias], partition_key, bool(grain_alias),
        )
        if missing:
            error_feedback = (
                "结果里少了分组列：" + "、".join(missing) + "。请按【分组要求】重写。"
            )
            note("guard", "分组列缺失，要求重写")
            continue
        result = candidate
        written_limit = outcome.written_limit
        break

    if result is None:
        return PipelineResult(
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
    if result.row_count == 0:
        return PipelineResult(
            ok=False,
            question=question,
            message=(
                f"分区 {clause} 里查不到符合条件的数据。这可能是过滤条件太严，"
                f"也可能是该区间确实没有数据——请确认一下再问，我不会把它当成 0 汇报。"
            ),
            sql=sql,
            result=result,
            card=card,
            intent=intent,
            steps=steps,
        )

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
    # `written_limit` 是模型**自己写的**那个 LIMIT——我们补的兜底 LIMIT 已经在
    # `_written_limit` 里排除了。不区分的话，自己补进去的 `LIMIT 10000` 会被当成
    # "SQL 自己带了 LIMIT"，于是每一片都多一句"序列可能不全"：假警报同样有害，
    # 它会训练用户忽略这一行。
    # **只有真的顶到那个 LIMIT 才算截断**：模型常常随手写 `LIMIT 1000`，而结果只有
    # 27 行——按"写了 LIMIT 就警告"判，用户会看到"只取了前 1000 行，合计可能不是全量"，
    # 而那条结果其实是完整的。假警报一多，真正截断时那句提示就没人看了。
    hit_written_limit = written_limit is not None and result.row_count >= written_limit
    truncated = result.row_count >= settings.row_limit or hit_written_limit
    if hit_written_limit:
        impact += f"；注：SQL 自己带了 LIMIT {written_limit}，序列可能不全"
    if result.row_count >= settings.row_limit:
        impact += f"；注：结果顶到行数上限 {settings.row_limit}，序列可能不全"

    message = attribution.build_material(
        card=card,
        question=question,
        window_label=window_label,
        grain=grain,
        grain_label=grain_label,
        grain_column=grain_alias,
        p_start=p_start,
        p_end=p_end,
        result=result,
        dimensions=dimensions,
        truncated=truncated,
        sql=sql,
        impact=impact,
        dimension_menu=menu,
        widen_note=widen_note,
        # 把**这一次**也算进已查：材料是给模型看完接着写报告的，
        # 少算这一次的话它会以为这个维度还没查、再查一遍（白扫一个分区）。
        # 能走到这里说明这次查询是成功的（失败的各条路径都提前 return 了）。
        queried_slices=[*queried_slices, list(dimensions)],
        menu_dims=[c.name for c in _usable_dimensions(card, entity_filters)],
    )
    return PipelineResult(
        ok=True,
        question=question,
        message=message,
        sql=sql,
        result=result,
        card=card,
        intent=intent,
        steps=steps,
        data_only=True,
        impact=impact,
        dimensions=list(dimensions),
    )


def _run_impl(
    question: str,
    *,
    llm: LLMClient | None = None,
    kb: MetricCatalog | None = None,
    datasource: DataSource | None = None,
    emit: Emitter | None = None,
    approve: Approver | None = None,
    today: date | None = None,
    output_dir: Path | None = None,
    conversation: Conversation | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    attribution_mode: bool = False,
    attribution_slices: list[list[str]] | None = None,
    loop_driven: bool = False,
    deadline: float = 0.0,
    conditions: QueryConditions | None = None,
    structured: bool = False,
    pre_intent: Intent | None = None,
    pre_is_followup: bool = False,
) -> PipelineResult:
    settings = get_settings()
    emit = emit or _noop
    cancelled = is_cancelled or (lambda: False)
    deadline = deadline or (time.monotonic() + settings.max_agent_seconds)
    output_dir = output_dir or OUTPUT_DIR
    kb = kb or KnowledgeBase()
    steps: list[str] = []
    # 这两个字段有多条返回路径，统一在这里兜住，免得某条路径漏了
    is_followup = False
    resolved_time = ""
    # 和上面两个一样先兜住：异常处理器要能安全地把它带上。
    # 解析出来的槽位对**失败**的轮次同样有意义——对账区靠它认"这条是维度拆解
    # 还是按期序列"（试了一片维度、被拒了，不该被标成按期序列）。
    intent: Intent | None = None
    card: MetricCard | None = None
    # **这一轮实际走的是不是归因分支**（不管成没成）。它和 `attribution_mode` 不是
    # 一回事：快路径上 `attribution_mode=False`（那是个轮次标志），但解析层判出
    # `intent.attribution=True` 时工具照样进归因分支、照样回材料。两者不一致时，
    # "记不记轮次""进不进对账区"必须按**实际走的那条**算——否则那条材料会被当成
    # 报告写进历史（重开会话看到一坨模板占位符），而模型随后写的真报告被顶掉。
    is_attribution_round = False

    def _result(**kw) -> PipelineResult:
        kw.setdefault("attribution", is_attribution_round)
        return PipelineResult(is_followup=is_followup, resolved_time=resolved_time, **kw)

    def note(step: str, message: str) -> None:
        """记一步进度。**绝不抛异常。**

        `emit` 是调用方注入的（网页那条走 `loop.call_soon_threadsafe`），它抛出去
        不该把这一轮取数一起带走：进度推不到前端是小事，已经真金白银查到的数、
        算好的图和写好的解读丢了是大事——而这条链上的 `note` 有几十处，
        漏掉任何一处都会从"缺一步进度"升级成"整轮失败"。
        """
        steps.append(message)
        try:
            emit(step, message)
        except Exception as e:  # noqa: BLE001
            logger.warning("推送进度失败（不影响本次取数）：%s", e)

    try:
        # 还没开始就发现客户端走了：连意图解析那一次 LLM 调用都省掉
        if cancelled():
            note("取消", "客户端已断开，本轮不开始")
            return _result(
                ok=False, question=question, message="已取消（客户端断开连接）。", steps=steps
            )

        llm = with_budget(llm or build_llm(), deadline, cancelled)
        datasource = BudgetedDataSource(datasource or build_datasource(), deadline, cancelled)

        # ---- [1] 意图解析 ----
        # 有上一轮就做"槽位合并"而不是从零解析——"近7天呢"单独看没有指标，
        # 接上上一轮才有意义。判断是接上还是换话题交给 LLM，代码不猜。
        note("parse", "正在理解你的问题…")
        previous = conversation.last_intent() if conversation else None
        if conditions is not None:
            intent = conditions.to_intent()
            is_followup = previous is not None
            note("parse", "使用已确认的查询条件，跳过自然语言解析")
        elif pre_intent is not None:
            # **首步理解已经解析过这一句**：同一轮同一句不再问模型第二次。
            # 复制一份，避免工具后续纠正指标/维度时改到会话或调用方的对象。
            intent = pre_intent.model_copy(deep=True)
            is_followup = bool(pre_is_followup)
            if is_followup:
                note(
                    "parse",
                    f"接着上一轮（{previous.metric if previous else ''}）问：{_slot_summary(intent)}",
                )
            else:
                note("parse", f"使用首步理解结果：{_slot_summary(intent)}")
        elif previous is not None:
            intent, is_followup = parse.parse_followup(
                question, previous, llm, settings.model_parse or settings.model_sql, kb.cards, today=today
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
                question, llm, settings.model_parse or settings.model_sql, kb.cards, today=today
            )

        # **多个独立指标不能在一条查询里悄悄只答一个。** 原话用「和/与/、」并列
        # 点名了两张卡片（「支付金额和退款金额分别是多少」）时，模型往往只给一个
        # metric（甚至一个都不给）；执行链路一次只交付一个指标，必须说清并列出
        # 识别到的指标，执行 0 次 SQL（见 `_parallel_metrics` 的最长别名匹配）。
        if conditions is None:
            parallel = _parallel_metrics(question, kb)
            if parallel:
                labels = "、".join(
                    f"「{card.aliases[0] if card.aliases else card.metric}」"
                    f"（{card.metric}）"
                    for card in parallel
                )
                note("parse", "识别到多个独立指标，本轮不执行取数")
                return _result(
                    ok=False,
                    question=question,
                    message=(
                        f"这句话同时要查 {len(parallel)} 个独立指标：{labels}。"
                        f"一次查询只能交付一个指标，所以这次没有执行取数。"
                        f"请分开提问，例如每次只问其中一个指标；"
                        f"也可以用条件编辑器选择指标后分别查询。"
                    ),
                    intent=intent,
                    steps=steps,
                    final_answer=True,
                    conversation_id=conversation.id if conversation else "",
                )
        if "metric" in intent.missing:
            # 归因类问题（"分析下什么原因"）压根没说指标时，给一句**能照着说的话**。
            # 以前这里只有取数版的引导，而归因的上下文完全不同——用户上一轮刚看过
            # 一组数，问"什么原因"，引导他还得说一遍指标名是多余的。
            message = (
                "你想分析哪个指标的变化？可以说「9月通话收入为什么跌」这样，"
                "我会按这张卡片声明的维度拆开，把这一段的走势拉出来看。"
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
        if conditions is None:
            card = _recheck_metric_by_alias(card, question, kb, note)
        # **纠正要写回意图**：下一轮追问继承的是 `Turn.intent`，而 `Turn.metric`
        # 用的是 `card.metric`——只改卡片不改意图的话，两者会不一致，用户接着问
        # 「分析下什么原因」时继承到的是**没纠正的那个指标**。
        # 实测症状：第一轮把「总收入」选成 net_revenue 又被纠正成 payment_amount，
        # 第二轮继承了 net_revenue——而它是多表卡片、没有可拆维度，归因直接被拒，
        # 用户看到的是一句"这次没做归因"。
        if card.metric and card.metric != intent.metric:
            intent.metric = card.metric

        # ---- [2.5] 原话里**明确的**平台限定 / 排名 ----
        # 模型漏掉这些条件时，编译出来的 SQL 照样语法正确、数字看着正常，只是覆盖面
        # 完全不同（全平台 / 全量）。这里在执行之前用原话与卡片声明核对：
        #   - 平台：能确定就补进筛选和受限参数；无法确定就提示，不补任何未确认条件。
        #   - 排名：确定 N 后强制 limit/排序；旧入口则核对生成的 SQL 真的兑现了。
        # 已确认的 conditions 是用户选定的存量参数，跳过这一段。
        required_platform: tuple[str, list[str]] | None = None
        required_rank: int | None = None
        required_rank_descending: bool | None = None
        required_rank_column = ""
        clear_rank = False
        if conditions is None:
            clear_rank = parse.clears_rank(question)
            rank_n = parse.explicit_rank(question)
            if rank_n is not None:
                direction = parse.rank_direction(question)
                if direction == "conflict":
                    return _result(
                        ok=False, question=question, card=card, intent=intent, steps=steps,
                        final_answer=True,
                        message=(
                            f"这句话的排名方向同时出现了升序和降序，无法确认要取"
                            f"「前 {rank_n} 名」里的哪一端；请只保留一个方向"
                            f"（如「升序前{rank_n}名」或「前{rank_n}名」）。"
                        ),
                    )
                # 用户明确说「升序 / 最低 / 从低到高」时按指标升序；没给方向或
                # 「最高/最多」才沿用普通 Top N 的降序。
                required_rank_descending = direction != "asc"
                if rank_n > settings.row_limit:
                    return _result(
                        ok=False, question=question, card=card, intent=intent, steps=steps,
                        final_answer=True,
                        message=(
                            f"原话要求的「前 {rank_n} 名」超过了默认安全行数上限 "
                            f"{settings.row_limit}，无法确认能完整给出这个排名；"
                            f"请把 N 调小，或先加筛选缩小范围。"
                        ),
                    )
                if intent.attribution or attribution_mode:
                    return _result(
                        ok=False, question=question, card=card, intent=intent, steps=steps,
                        final_answer=True,
                        message=(
                            f"归因分析暂不支持「前 {rank_n} 名」这类排名限定；"
                            f"请先按排名查一次数，再对这一期问原因。"
                        ),
                    )
                if not card.is_multi_table:
                    word = parse.rank_dimension_word(question)
                    if word:
                        try:
                            resolved = retrieve.resolve_dimensions(card, [word], kb)
                        except KnowledgeBaseError as error:
                            return _result(
                                ok=False, question=question, card=card, intent=intent,
                                steps=steps, final_answer=True,
                                message=f"排名条件无法确认：{error}",
                            )
                        try:
                            existing_dimensions = retrieve.resolve_dimensions(
                                card, intent.dimensions, kb
                            ).columns
                        except KnowledgeBaseError:
                            existing_dimensions = []
                        rank_columns = resolved.columns
                        required_rank_column = rank_columns[0] if rank_columns else ""
                        business_hints = [
                            dimension for dimension in intent.dimensions
                            if not retrieve.normalize_time_grain(dimension)
                        ]
                        # **单一明确排名对象必须就是最终分组**：模型偶尔会误填一个
                        # 与排名对象无关的分组（「前2名产品」却给「渠道」）。直接追加
                        # 会让 SQL 按 (渠道, 产品) 组合排名——「前2名」看到的不是
                        # 产品前 2 名，数字看着正常却不是用户要的答案。
                        extras = [
                            column for column in existing_dimensions
                            if column not in rank_columns
                        ]
                        if rank_columns and extras:
                            extra_hints = [
                                hint
                                for hint, column in zip(
                                    business_hints, existing_dimensions, strict=False
                                )
                                if column in extras
                            ]
                            if any(
                                _dimension_mentioned(question, hint, card)
                                for hint in extra_hints
                            ):
                                return _result(
                                    ok=False, question=question, card=card, intent=intent,
                                    steps=steps, final_answer=True,
                                    message=(
                                        f"这句话同时要求按「{'、'.join(extra_hints)}」分组、"
                                        f"又按「{word}」取前 {rank_n} 名；一条 SQL 只能按"
                                        f"一组维度排名，无法确认是「{word}」整体前 {rank_n} 名"
                                        f"还是每个分组内各取前 {rank_n} 名。"
                                        f"请只保留一个分组或排名对象。"
                                    ),
                                )
                            # 原话没提这些分组：按模型误填处理，丢掉它们，只保留
                            # 排名对象（时间粒度照旧保留），保证分组与排名对象一致。
                            intent.dimensions = [
                                dimension for dimension in intent.dimensions
                                if retrieve.normalize_time_grain(dimension)
                            ]
                            existing_dimensions = [
                                column for column in existing_dimensions
                                if column in rank_columns
                            ]
                        # 已经是同一个物理列（用户说「产品」，意图里也是「产品」）时
                        # 不能再追加一次，否则 GROUP BY app_name, app_name 会重复分组。
                        if rank_columns and rank_columns[0] not in existing_dimensions:
                            intent.dimensions.append(word)
                    business = [
                        dimension for dimension in intent.dimensions
                        if not retrieve.normalize_time_grain(dimension)
                    ]
                    if word and not business:
                        return _result(
                            ok=False, question=question, card=card, intent=intent,
                            steps=steps, final_answer=True,
                            message=(
                                f"要按「前 {rank_n} 名」排名，需要先说明按哪个业务维度"
                                f"（如产品、平台、渠道）；当前指标无法把「{word}」当成可拆维度。"
                            ),
                        )
                    if not word and not intent.dimensions:
                        return _result(
                            ok=False, question=question, card=card, intent=intent,
                            steps=steps, final_answer=True,
                            message=(
                                f"要按「前 {rank_n} 名」排名，需要先说明按哪个维度"
                                f"（如「前{rank_n}名产品」或「按天前{rank_n}名」）。"
                            ),
                        )
                required_rank = rank_n
            platform_requirement, platform_error = _platform_requirement(question, card, kb)
            if platform_error:
                return _result(
                    ok=False, question=question, card=card, intent=intent, steps=steps,
                    final_answer=True, message=platform_error,
                )
            required_platform = platform_requirement
            if required_platform is not None:
                column, values = required_platform
                phrase = f"平台为{'或'.join(values)}"
                if phrase not in intent.filters:
                    intent.filters.append(phrase)
                note(
                    "parse",
                    f"原话明确限定平台：{column} = {'、'.join(values)}（已写入查询条件）",
                )
        if (
            card.metric in {"ug_spend", "ug_roas"}
            and card.source_table.split(".")[-1] == "dws_ug_level_stat_di"
            and "level = 'campaign'" in card_filter_fragments(card.required_filters)
        ):
            old_scope = (
                (conditions is not None or is_followup)
                and conversation is not None and _reuses_account_level(conversation)
            )
            hints = list(intent.dimensions)
            if conditions is None:
                hints.extend([question, *intent.filters])
            if old_scope or re.search(r"账户|帐户|账号|\baccount\b", " ".join(hints), re.IGNORECASE):
                reason = (
                    "这条历史使用原账户层，不能按原口径复跑。"
                    if old_scope else "此指标不支持按账户查询。"
                )
                account_help = (
                    "查账户花费请切换到知识库模式，选择「账户级花费」。" if kb.mode == "mcs"
                    else "查账户花费请新建查询并选择「账户级花费」。"
                )
                return _result(
                    ok=False, question=question, card=card, intent=intent, steps=steps,
                    message=(
                        reason + "当前投放花费和 ROAS 使用计划层。" + account_help
                        + "要查计划层，请新建查询并选择「广告计划名称」。"
                    ),
                )
        if card.is_multi_table and (structured or kb.mode != "knowledge") and not intent.plan and re.search(
            r"排名|最高|最低|排序|升序|降序|\btop\s*\d+\b|前\s*[一二两三四五六七八九十百\d]+\s*[名条位]",
            question, re.IGNORECASE,
        ):
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                message="该多表指标暂不支持自定义排序或 Top N，请去掉排名条件后重试。",
            )
        if card.is_multi_table and intent.plan and (
            intent.plan.filters or intent.plan.having or intent.plan.limit is not None
            or intent.plan.order_by != "metric" or intent.plan.descending is not None
        ):
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                message="该多表指标暂不支持附加筛选、排序或 Top N，请清除这些条件后重试。",
            )
        if intent.filters and (card.is_multi_table or intent.attribution or attribution_mode):
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                message="本次包含额外筛选：" + "、".join(intent.filters)
                + "。多表指标和归因暂不支持这些筛选，请去掉筛选或查询对应的单表指标。",
            )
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
            # 业务维度（渠道、产品…）拆不了：多表 SQL 按卡片声明的关联键对齐，
            # 少一个维度两边就对不上。**必须明确拒绝**——静默忽略的话，
            # 「各渠道的退款率」会拿到一个看着正常的总量，解读还会把它说成
            # "只有一个渠道/产品"（实测），用户分不出这不是他问的拆解。
            business_dimensions = [
                dimension
                for dimension in intent.dimensions
                if not retrieve.normalize_time_grain(dimension)
            ]
            if business_dimensions:
                return _result(
                    ok=False,
                    question=question,
                    message=(
                        f"「{card.qualified}」是多表指标，SQL 按卡片声明的关联键拼装，"
                        f"不支持按「{'、'.join(business_dimensions)}」拆解。"
                        "可以按天 / 周 / 月等时间粒度看，"
                        "或换一张支持该维度的单表指标。"
                    ),
                    card=card,
                    intent=intent,
                    steps=steps,
                )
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

        # ---- [4.5] 归因：问"为什么变"时，工具回数据、报告由模型写 ----
        # **判据是"这一轮是不是归因轮"**（`attribution_mode`），不只是这一句问话：
        # 归因轮里模型会拆好几个切片（「各产品的订单数」），那些问句本身不含"为什么"，
        # 按问句判会把它们当普通取数、把数据当成品回答交出去。
        #
        # 只有声明了可拆维度的卡片能做。`entity_columns` 为空的多表卡片做不了——
        # 它的 SQL 本来就是每天一行、指标是比率，"区间总计"不是一个能直接查出来的数。
        # **做不了的时候不能装作做了**：如实说明，然后照常把趋势给出来。
        attribution_notice = ""
        if intent.attribution or attribution_mode:
            is_attribution_round = True
            # 走同一个 helper，别在这里再抄一遍"哪些维度能用"——菜单、
            # "还没查"清单、可拆判定三处必须永远一致
            splittable = _usable_dimensions(card, entity_filters)
            # `{date}` 锚定的卡片做不了归因：口径把日期钉死在某一天，而归因必须跨期
            # ——每一期都会拿同一个日期去算，序列是同一个数的 N 份拷贝。
            # **判据看卡片，不看这次的时间槽**：问「昨天 dau 为什么跌」时 slot 只有
            # 一天，但 `_run_attribution` 会在内部扩成 7 天，扩窗之后照样是同一份拷贝。
            if _date_anchored_card(card):
                return PipelineResult(
                    ok=False,
                    question=question,
                    message=_date_anchored_message(card, attribution=True),
                    card=card,
                    intent=intent,
                    steps=steps,
                )
            if not loop_driven:
                # **没有循环驱动**（飞书那条直接调 `pipeline.run`）：归因要"工具回材料、
                # 模型读完写报告"，而这条路上没有人读材料、也没有人写报告——返回的
                # `data_only` 结果会被 `lark.answer_card()` 原样当卡片正文发出去，
                # 用户收到的是一份带 `[根据用户问题填写标题]` 的模板。
                # 与其把内部提示词发给用户，不如照常给这一段数 + 说清这条通道做不了分析。
                #
                # 别用 `attribution_mode` 判这件事：它只说明"这句话里有没有归因词"，
                # 而 `parse_followup` 会让追问继承归因意图（「那9月12到9月20呢」）
                # ——那会把网页上正常的追问错误地打回普通取数。
                attribution_notice = (
                    "\n\n（这次没做原因分析：这条通道里没有「模型读完数据写报告」那一环。"
                    "想看归因请在网页上问这一句——下面先给你这一段的数）"
                )
                note("attribution", "无循环驱动，改为给数据")
            elif card.is_multi_table or not splittable:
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
                attribution_outcome = _run_attribution(
                    question=question,
                    card=card,
                    intent=intent,
                    kb=kb,
                    llm=llm,
                    datasource=datasource,
                    entity_filters=entity_filters,
                    time_slot=time_slot,
                    # 上一轮是**按什么粒度看的**（「按月汇总」→ month）：粒度跟着它走，
                    # 但只在区间确实装得下两期时才用（`_attribution_grain` 判）。
                    grain_hint=_grain_hint(previous, intent),
                    settings=settings,
                    steps=steps,
                    note=note,
                    approve=approve,
                    cancelled=cancelled,
                    queried_slices=attribution_slices or [],
                    deadline=deadline,
                )
                attribution_outcome.is_followup = is_followup
                attribution_outcome.resolved_time = resolved_time
                attribution_outcome.conversation_id = conversation.id if conversation else ""
                # 这条路径**不经过 `_result` 工厂**（`_run_attribution` 自己造对象），
                # 所以"走了归因分支"这个标记得在这里补上——
                # 漏掉它的后果很具体：这条给模型看的材料会被当成报告写进会话，
                # 而模型随后真正写的那份报告反而进不了历史。
                attribution_outcome.attribution = is_attribution_round
                return attribution_outcome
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
                    is_cancelled=cancelled,
                    deadline=deadline,
                )
            else:
                p_start, p_end, partition_note = resolve_partition_or_raise(
                    time_slot,
                    card.source_table,
                    datasource,
                    partition_key=partition_key,
                    fallback_days=settings.partition_fallback_days,
                    is_cancelled=cancelled,
                    deadline=deadline,
                )
        except (PartitionNotReady, PartitionCheckUnavailable, QueryCancelled) as e:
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
        # **跨多天的两个硬约束。** 判据用**实际要查的分区**，不用用户的时间槽：
        # 分区回退（T-1 没产出）可能把区间缩成一天，那时按单天算就是对的。
        #
        # ① `{date}` 锚定的卡片：`last_visit_date = '{date}'` 只能锚一天，
        #    以前跨天会拿起始日算出来、正文却写整个区间（看着完全正常）。
        if p_start != p_end and _date_anchored_card(card):
            return _result(
                ok=False,
                question=question,
                message=_date_anchored_message(card, attribution=False),
                card=card,
                intent=intent,
                steps=steps,
            )
        # ② 近 7 天滚动窗口的卡片：相邻分区大面积重叠，`sum(分子)/sum(分母)` 会把
        #    同一批明细算好几次。按天分组是安全的（每行是当天分区的滚动值），
        #    按周/月或不分组都不行。
        if (
            p_start != p_end
            and card.rolling_window
            and not _daily_series_only(ctx.time_grains)
        ):
            return _result(
                ok=False,
                question=question,
                message=_rolling_window_message(card),
                card=card,
                intent=intent,
                steps=steps,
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
        use_compiler = structured or conditions is not None or kb.mode != "knowledge"
        error_feedback = ""
        failure_message = f"重试 {settings.max_sql_retry} 次仍未成功，交给人工看一下。"
        sql = ""
        df = None
        written_limit: int | None = None
        # 自由文本还可能包含筛选、排序等要求，不能仅凭基础槽位拼 SQL 后丢弃原问题。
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
                    deadline=deadline,
                    is_cancelled=cancelled,
                    structured=use_compiler,
                    previous_plan=(
                        previous.plan
                        if is_followup and previous and previous.metric == intent.metric else None
                    ),
                    required_platform=required_platform,
                    required_rank=required_rank,
                    required_rank_descending=required_rank_descending,
                    required_rank_column=required_rank_column,
                    clear_rank=clear_rank,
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
            if outcome.df is None:
                error_feedback = outcome.error_feedback
            else:
                # 分组维度是**义务**，不是建议：模型把 platform 换成 pay_source
                # 也会跑通、图也画得出来，只是数字回答的是另一个问题。
                # 归因切片一直有这道检查，普通取数这条路此前漏着。
                columns = [str(column).lower() for column in outcome.df.columns]
                missing = _missing_group_columns(
                    columns, dimensions, grain_aliases, partition_key, bool(ctx.time_grains),
                )
                if missing:
                    error_feedback = (
                        "结果里少了分组列：" + "、".join(missing) + "。请按【分组要求】重写。"
                    )
                    note("guard", "分组列缺失，要求重写")
                else:
                    df = outcome.df
                    written_limit = outcome.written_limit
                    break
            # 参数一旦编译成功就会保存在 intent.plan，下一轮会生成完全相同的 SQL。
            if use_compiler and intent.plan is not None:
                failure_message = "按查询条件编译的 SQL 未能完成取数。"
                break

        if df is None:
            return _result(
                ok=False,
                question=question,
                message=(
                    f"{failure_message}\n\n"
                    f"最后一版 SQL：\n{sql}\n\n最后一次的错误：{error_feedback}"
                ),
                sql=sql,
                card=card,
                intent=intent,
                steps=steps,
            )

        result = to_query_result(df, sql, ctx.table, partition_clause)
        # 截断有**两个**来源，两个都要标，否则回答里的"合计"会被读成全量合计：
        #   ① 顶到 row_limit（取回来这么多，可能还有）
        #   ② 模型自己在 SQL 里写了 `LIMIT n`（n 比 row_limit 小）——那时 row_count 根本
        #      没到上限，只看 ① 的话 `truncated` 是 False，而实际上只取了前 n 行
        #      （还常常是**按度量降序**的前 n 行），"合计"就成了部分和。
        #      归因那条路早就处理了这件事（写进 `impact`），普通取数这条路一直漏着。
        truncation_note = ""
        if result.row_count >= settings.row_limit:
            result.truncated = True
            truncation_note = (
                f"结果达到行数上限 {settings.row_limit} 行，只取了前 {settings.row_limit} 行，"
                f"下面的合计不是全量——需要全量请加过滤条件缩小范围"
            )
        elif written_limit is not None and result.row_count >= written_limit:
            # 同上：只有真顶到这个 LIMIT 才算截断。模型随手写 `LIMIT 1000` 而结果只有
            # 几十行时，"下面的合计可能不是全量"是**假警报**，会让人不再看这一行。
            result.truncated = True
            truncation_note = (
                f"这条 SQL 自己带了 LIMIT {written_limit}，只取了前 {written_limit} 行，"
                f"下面的合计可能不是全量"
            )
            note("execute", f"SQL 自带 LIMIT {written_limit}，结果可能不全")
        elif written_limit is not None:
            note("execute", f"SQL 自带 LIMIT {written_limit}，但只返回 {result.row_count} 行，未截断")
        note("execute", f"查询完成，返回 {result.row_count} 行")

        # 口径透明：SQL 里多出来的、没被卡片/实体/分区认领的过滤条件**必须报出来**。
        # 十二类护栏只核"卡片声明的过滤有没有漏"，不核"有没有多"——模型多写一句
        # `AND app_name = 'sitin'`，用户以为在看全平台、实际看的是 sitin，数字全变而
        # 界面完全正常。这是本项目自己认定的"最危险的失败"，而这个函数此前
        # **只接在归因那条路上**，普通单表取数（最常走的那条）反而完全没有检测。
        extra = extra_filters(
            sql,
            partition_key=partition_key,
            required_filters=multitable.declared_filters(card, partition_clause),
            entity_filters=entity_filter_fragments(entity_filters),
        )
        if extra:
            note("guard", f"SQL 包含卡片固定口径之外的筛选：{'、'.join(extra)}")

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

        # ---- [8] 呈现：解读与出图**并发**跑 ----
        # 这两个调用彼此独立（都只吃"问题 + 结果"），串行做等于白等一个完整的模型往返
        # ——实测一次调用约 1.9 秒。省下的正是"数已经查到、页面还在转"的那一段，
        # 是用户体感最强的地方。
        #
        # 两个函数都**自己吞掉异常**（降级成"只给数字" / "不出图"），所以并发不会把
        # 任何一条失败路径放大成整轮的失败——数已经到手了，呈现层的加分项丢了就丢了。
        ratio = _ratio_hint(card, result)
        with ThreadPoolExecutor(max_workers=2) as pool:
            answer_future = pool.submit(
                _interpret_answer,
                question,
                result,
                card,
                ratio,
                llm,
                settings.model_interpret or settings.model_sql,
                note,
            )
            option_future = pool.submit(
                _chart_option,
                question,
                result,
                card,
                llm,
                settings.model_chart or settings.model_interpret or settings.model_sql,
                settings.max_chart_retry,
                note,
            )
            answer = answer_future.result()
            option = option_future.result()
        # 数字的"统计范围"必须跟着数字走：这句话会被粘进文档、转发到群里，
        # 光看数字不知道它是哪天的。分区回退时尤其要写——问"昨天"拿到前天的数，
        # 正文不写就是静默错日期（以前只有 SSE 的过程日志和图表页有这行说明）。
        answer = f"{answer}\n\n（统计范围：{partition_clause}"
        if partition_note:
            answer += f"；{partition_note}"
        if result.truncated and truncation_note:
            # 截断必须写在数字旁边：不写的话，"合计"看起来是全量合计
            answer += f"；{truncation_note}"
        answer += "）"
        if extra:
            # 口径被悄悄收窄这件事要写在**数字旁边**，不能只进过程日志：
            # 用户拿走的通常只是这段正文（粘进文档、转发到群里）。
            answer += (
                f"\n\n（附加筛选：{'、'.join(extra)}。这些条件不属于卡片固定口径，"
                "请核对是否符合本次查询要求。）"
            )
        if attribution_notice:
            answer += attribution_notice

        html_path = None
        if option is not None:
            title = (
                f"{card.definition}"
                if not dimensions
                else f"{card.definition}（按 {'、'.join(dimensions)}）"
            )
            # **图表文件 I/O 只是发布步骤**：磁盘满、权限、路径过长都可能让
            # `render_html` 抛 OSError。数已经查到、option 也有效，不能因此
            # 把整轮变成失败——网页仍有内联图和数据表，飞书仍能回数字卡片。
            try:
                meta = chart_mod.render_meta(card, result, partition_note, card.refresh)
                html_path = chart_mod.render_html(
                    title, option, answer, meta, output_dir / _artifact_name(question)
                )
            except Exception as e:  # noqa: BLE001 — 产物文件失败不影响已查到的数据
                logger.warning("图表文件写入失败（本次只给数据和图配置）：%s", e)
                note("chart", "图表文件写入失败，本次只给数据和图配置")
                html_path = None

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

    except (ModelCallCancelled, ModelDeadlineExceeded) as e:
        return _result(ok=False, question=question, message=str(e), intent=intent, card=card, steps=steps)
    except MetricNotRecorded as e:
        if kb.mode != "knowledge":
            return _result(ok=False, question=question, message=str(e), intent=intent, steps=steps)
        # 指标没录入：如实说，绝不挑一张表试。顺手推一条给维护者——
        # 知识库里该有哪些指标是用户问出来的，不问不知道
        try:
            # 排行要排除"已经补上"的旧记录——别名也算补上了，
            # 否则用户按别名问过的那条会永远挂在待办里
            # 起个和上面 `resolved`（维度解析结果）不撞的名字：同名两种类型，
            # 读的人要回头看三行才知道这是哪个
            resolved_metrics = {card.metric for card in kb.cards}
            resolved_metrics |= {alias for card in kb.cards for alias in card.aliases}
            notify.notify_missing_metric(e.metric, question, resolved=resolved_metrics)
        except Exception as err:  # noqa: BLE001 — 通知失败绝不能影响给用户回话
            logger.warning("推送未录入指标通知失败：%s", err)
        note("retrieve", f"「{e.metric}」未录入，已通知维护者补充")
        return _result(ok=False, question=question, message=str(e), intent=intent, steps=steps)
    except KnowledgeBaseError as e:
        # 其他知识库问题（表查不到、**维度没声明**等）：同样如实说。
        # 带上 `intent`：维度白名单那道校验跑在 [2]，比归因分支还早，
        # 这条失败产物要能说清自己是一次"维度拆解"的尝试。
        return _result(ok=False, question=question, message=str(e), intent=intent, card=card, steps=steps)
    except ValueError as e:
        return _result(ok=False, question=question, message=str(e), intent=intent, card=card, steps=steps)


def _entity_filter_error(filters: dict[str, str | list[str]], card: MetricCard, kb: MetricCatalog) -> str:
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
        f"如果字典里这个实体的 column 写错了，改 entities/ 下对应的 yaml"
    )


def _is_distinct_count_card(card: MetricCard) -> bool:
    """这个指标的每组值是**独立去重**的吗（跨组求和会重复计数）？

    单表看 `compute.expression`；多表的去重计数写在**分量**里
    （`count(distinct t1.uid)`），而 `compute.expression` 只是 `分子 / 分母`——
    只看后者会把明细去重卡当成普通比率，摘要里给出一个「按天相加的比率」。
    """
    pattern = r"\bcount\s*\(\s*distinct\b"
    if card.is_multi_table:
        return not card.join.pre_aggregate and any(
            re.search(pattern, mask_literals(component.value), re.IGNORECASE)
            for component in card.components
        )
    return bool(re.search(pattern, mask_literals(card.compute.expression), re.IGNORECASE))


def _interpret_answer(
    question: str,
    result: QueryResult,
    card: MetricCard,
    ratio: tuple[bool, tuple[str, str] | None],
    llm: LLMClient,
    model: str,
    note: Callable[[str, str], None],
) -> str:
    """[8a] 解读。**永不抛异常**——它跑在并发里，异常会污染另一条线的结果。

    数已经查到了，解读写不出来不该把数也丢掉，所以降级链是
    "模型解读 → 代码拼的数字摘要 → 一句如实说明"。
    """
    is_distinct_count = _is_distinct_count_card(card)
    try:
        text = interpret.interpret(
            question,
            result,
            card.definition,
            llm,
            model,
            measure_name=card.metric,  # 用指标名认出哪一列是度量
            # 比率指标多行时不能求和——要给 sum(分子)/sum(分母)，
            # 拿不到分子分母列就退成"逐行如下"，总之不能给假数
            is_ratio=ratio[0],
            ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count,
        )
        note("interpret", "解读完成")
        return text
    except Exception as e:  # noqa: BLE001
        logger.warning("解读失败，降级为只给数字：%s", e)
        note("interpret", f"解读失败，本次只给数字：{public_error_text(e, 120)}")
    try:
        return interpret.build_headline(
            result, card.definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count,
        )
    except Exception as fallback_error:  # noqa: BLE001
        # 连"只给数字"都失败了。**数必须交付**：这里是最后一道，
        # 再让异常穿透出去，用户拿到的是"取数过程中出错"——已经查到的数
        # 连同图表一起丢掉，正好违反这段代码自己的承诺。
        logger.warning("兜底的数字摘要也失败了：%s", fallback_error)
        return (
            f"{card.definition}：查询成功（{result.row_count} 行），"
            f"但本次没能生成可读的摘要，数据见下表与 SQL。"
        )


def _chart_option(
    question: str,
    result: QueryResult,
    card: MetricCard,
    llm: LLMClient,
    model: str,
    retries: int,
    note: Callable[[str, str], None],
) -> dict | None:
    """[8a] 图表 option。**永不抛异常**（同上）。

    画不出图不影响给数——图是呈现层的加分项。模型档位单独可配（`model_chart`）：
    把一份数据转成 ECharts JSON 是典型的"格式转换"，不需要旗舰模型。
    """
    try:
        option = chart_mod.make_option(
            question, result, llm, model, retries, measure_name=card.metric
        )
        note("chart", "图表已生成")
        return option
    except Exception as e:  # noqa: BLE001
        logger.warning("图表生成失败，降级为只给数据：%s", e)
        note("chart", f"图表生成失败，本次只给数据：{public_error_text(e, 120)}")
        return None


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
    if card.is_multi_table and not card.join.pre_aggregate:
        # **明细关联的去重计数不能跨天相加。** 分量值形如
        # `count(distinct t1.uid)`，把每天的去重人数加总再相除，
        # 得到的是「按天相加的比率」，而整段真值要重新按全区间去重。
        # 两者会不一致（同一个人两天都活跃时尤其明显），而那个数看着完全正常。
        # 拿不到真正的全区间分子分母，就退成「逐行如下」，不给假整体值。
        return True, None
    numerator, _, denominator = (part.strip() for part in expression.partition("/"))
    if card.is_multi_table:
        # 多表卡片的分子/分母是分量 key，结果里一定有这两列；表达式可能套了
        # coalesce（如 refund_rate 的 `coalesce(refund, 0) / payment`），不能只做
        # 字符串相等匹配，否则会把「能算整体值」误判成「算不出」。
        known = [component.key for component in card.components]
        num_keys = [key for key in known if re.search(rf"\b{re.escape(key)}\b", numerator)]
        den_keys = [key for key in known if re.search(rf"\b{re.escape(key)}\b", denominator)]
        if (
            len(num_keys) == 1
            and len(den_keys) == 1
            and num_keys[0] in result.columns
            and den_keys[0] in result.columns
        ):
            return True, (num_keys[0], den_keys[0])
    if numerator in result.columns and denominator in result.columns:
        return True, (numerator, denominator)
    return True, None


def _invented_measures(
    df,
    card: MetricCard,
    dimensions: list[str],
    extra_allowed: list[str] | None = None,
    *,
    measure_verified: bool = False,
) -> list[str]:
    """结果里哪些数值列是卡片没声明的——也就是模型自己发明了一个指标。

    只看**数值列**：多一个维度列无所谓（拆多了一列不影响那个数本身），
    但多一个数值列就是多一个口径没经确认的数，而它和其它列长得一模一样。
    多表指标的分量列（分子分母）是卡片声明过的，不算多出来的。

    单表卡片有一个例外：**模型把度量列换了个别名**。卡片写的是
    `sum(amount) AS call_revenue`，模型写成 `AS total_amount`——结果里只有一个
    数值列，值也是对的，那只是命名不同，不是"多算了一个指标"。以前这种情况
    会被判成发明指标、白烧一轮重试，还会把一句莫名其妙的"多出了卡片没有定义的列"
    回灌给模型。

    **但这个例外只在 `measure_verified=True` 时才成立**（= 护栏的度量表达式义务
    刚核对过 SELECT 里那个聚合就是卡片声明的那个）。没核对过的话，"声明列缺席 +
    恰好一个数值列"同样可能是"根本没算卡片那个度量、只回了一个自造指标"——
    那时整列放过等于**两道网同时失效**。有了这个前提，两道网才是互补的：
    护栏管表达式层、这里管列名层。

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
        return [] if measure_verified else extra
    return extra


def _is_numeric_column(series) -> bool:
    values = [value for value in series.tolist() if value is not None]
    return bool(values) and all(interpret.is_number(value) for value in values)


def resolve_time_safe(intent: Intent, card, today: date | None):
    """按卡片声明的时区解析时间——数仓里"昨天"是哪一天，取决于这张表怎么切分区。"""
    from src.partition import resolve_time

    return resolve_time(intent.time.expr, today=today, tz=card.partition.timezone)
