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
import math
import re
import secrets
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src import attribution, generate, interpret, multitable, notify, parse, retrieve, sql_expression
from src import chart as chart_mod
from src.budgeted_llm import ModelCallCancelled, ModelDeadlineExceeded, with_budget
from src.catalog import (
    KnowledgeBaseError,
    MetricCatalog,
    MetricNotRecorded,
    load_entities,
    metric_suggestions,
    name_boundary_re,
    normalize_name,
)
from src.config import OUTPUT_DIR, get_settings
from src.conversation import Conversation
from src.datasource import BudgetedDataSource, DataSource, QueryCancelled, build_datasource, to_query_result
from src.entity import filter_fragments as entity_filter_fragments
from src.entity import resolve_entity
from src.guard import (
    OB_MEASURE, check_sql, ensure_limit, extra_filters, extract_tables, has_having_clause,
    literal_comparisons, mask_literals, mentions_where_filter, qualify_tables,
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
    EntityColumn, EntitySlot, Intent, MetricCard, QueryConditions, QueryFilter, QueryPlan,
    QueryRecord, QueryResult, TimeSlot,
)
from src.partition import (
    GRAIN_LABELS,
    PartitionCheckUnavailable,
    PartitionNotReady,
    format_partition,
    resolve_partition_multi,
    resolve_partition_or_raise,
    time_grain_sql,
    today_in,
)
from src.query_compile import compile_sql

logger = logging.getLogger(__name__)

# 问句里出现这些字，说明用户要的**就是减法口径**（净营收、扣掉退款）——
# 这时模型选"净"类卡片是对的，不要再去纠正它
_SUBTRACTION_MARKERS = ("净", "扣", "减", "去掉", "剔除", "刨", "不含", "排除", "除去")

#: 并列枚举的连接词。只有两个**独立指标**之间出现它，才说明用户一次要多个指标。
#: 对比/差额类问法（「支付金额对比退款金额」「A比B多多少」）同样是一次要两个数——
#: 只交付其中一个会静默丢掉另一半，比拒绝更危险。
_PARALLEL_WORDS = re.compile(
    r"(?:和|与|及|以及|、|跟|同|还有|并且|同时|对比|相比|比|vs|差额|差异|多多少|少多少)",
    re.IGNORECASE,
)

#: 比率问法标记。带这些说法时，双指标命中可能只是在描述一张派生比率卡的分子/分母
#: （「支付金额和退款金额的比例」），不能当成「两个独立指标」拒绝。
_RATIO_QUESTION_RE = re.compile(r"比例|占比|率|占|除以|百分比|比率")

#: 「分别/列出来/各」这类词表示多值要拆开看，不能只给一个合计。
_MULTI_VALUE_BREAKDOWN_RE = re.compile(
    r"分别|各|每个|列出来|列出|拆开|分开|对比|比较", re.IGNORECASE,
)

#: 区间 + 「活跃用户数」但没明确说「日活/每天」时，用户要的是区间去重
#: （30 天 MAU / 一周 WAU），不是逐日 DAU 序列。
_PERIOD_ACTIVE_RE = re.compile(
    r"(?:近|最近|过去)\s*(?:\d+|[一二三四五六七八九十百]+)\s*(?:天|日|周)|"
    r"近一个月|最近一个月|过去一个月|上周|本周|上月|本月|上个?季度",
    re.IGNORECASE,
)
_DAILY_ACTIVE_HINTS = ("日活", "每天", "每日", "逐日", "dau")
#: 事件日活/月活卡片（含全球核对口径）；口径与时间粒度绑定，多处共用。
_DAU_METRICS = frozenset({"dau", "dau_global"})
_MAU_METRICS = frozenset({"mau", "mau_global"})


#: 「收入 + 投放 + 盈利」同句出现时，用户要的是复合指标 daily_profit，
#: 而不是把净收入和投放花费当成两个独立指标拒绝。实测原话：
#: 「最近一周的每日净收入和投放花费都是多少，每天能盈利多少钱」——
#: 这是用户最初要的「收入-退款-投放」利润问法，不能被并列指标守卫拦住。
_PROFIT_COMPOSITE_RE = re.compile(
    r"(?:净收入|净营收|收入|营收)[^。；;！!？?\n]{0,24}"
    r"(?:投放|花费|广告|成本)[^。；;！!？?\n]{0,24}"
    r"(?:盈利|利润|赚)"
    r"|(?:盈利|利润)[^。；;！!？?\n]{0,24}"
    r"(?:投放|花费|广告|成本)",
    re.IGNORECASE,
)

#: 「只看 / 仅 iOS」这类**明确的平台限定**。普通「按平台看」只是分组，不在这里。
_PLATFORM_FOCUS = re.compile(
    r"只看|仅看|只要|只统计|仅统计|只查|仅查|只留|仅留|只限|仅限|限定(?:为|在|于)?|"
    r"(?<!不)仅(?=\s*(?:平台\s*(?:为|是)?\s*)?(?:ios|android|苹果|安卓))",
    re.IGNORECASE,
)
_PLATFORM_TOKEN = re.compile(
    r"(?<![a-z])(?:ios|android|苹果(?:端)?|安卓(?:端)?)(?![a-z])", re.IGNORECASE,
)
_PLATFORM_VALUE = {
    "ios": "ios", "android": "android",
    "苹果": "ios", "苹果端": "ios", "安卓": "android", "安卓端": "android",
}
_PLATFORM_FILLER = ("限定为", "限定在", "平台", "为", "是", "在", "于", "端", "的")
_PLATFORM_CONNECTORS = ("以及", "和", "与", "及", "或", "、", "/", ",", "，")

#: **已知未录入的口语指标短语。** 模型经常把这类词硬靠到一张已录入的卡上，
#: 交付一个看着正常的错数（「付费率」→ pay_uv，「GMV」→ 支付金额，「ARPU」→ ARPPU）。
#: 命中且**当前模式没有同名卡片/别名**时，必须明确说未录入并给相近指标，执行 0 条 SQL。
#: 第三项是「出现这些限定语就放行」——「投放/归因/买量」修饰的「新增」可以是
#: 归因注册数 ug_register_uv，裸「新增」不是。
_UNRECORDED_METRIC_PHRASES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "付费率",
        "已录入的是付费用户数 pay_uv 和支付金额 payment_amount；"
        "付费率的分母（DAU 还是付费用户）需要口径 owner 先定义",
        (),
    ),
    (
        "新增用户",
        "已录入的是累计注册用户数 user_total（快照，不能当当天新增）和"
        "投放归因注册用户数 ug_register_uv（仅含投放归因）",
        # 「新增用户的支付金额」是 payment_amount + is_new_user 的合法问法，
        # 不能因为带了「新增」就拦；只有裸问「新增用户多少」才澄清。
        ("投放", "归因", "买量", "渠道", "af", "appsflyer", "支付", "金额", "收入", "花费", "成本"),
    ),
    (
        "新增量",
        "已录入的是新增安装 appsflyer_install、投放归因注册数 ug_register_uv 或"
        "累计注册用户数 user_total；请说明是哪一个",
        ("投放", "归因", "买量", "渠道", "af", "appsflyer"),
    ),
    ("gmv", "已录入的是支付成功金额 payment_amount（GMV 不等同于它）", ()),
    ("arpu", "已录入的是 ARPPU arppu（分母是付费用户，不是 DAU）", ()),
    ("ltv", "生命周期价值需要口径 owner 先定义", ()),
    ("留存率", "留存口径需要口径 owner 先定义", ()),
    ("留存", "留存口径需要口径 owner 先定义", ()),
    ("毛利率", "已录入的是每日利润 daily_profit（收入 - 退款 - 投放），不是毛利率", ()),
    ("净利率", "已录入的是每日利润 daily_profit（收入 - 退款 - 投放），不是净利率", ()),
    ("转化率", "转化口径需要口径 owner 先定义", ()),
    ("毛利润", "已录入的是每日利润 daily_profit（收入 - 退款 - 投放），不是毛利", ()),
    ("净利润", "已录入的是每日利润 daily_profit（收入 - 退款 - 投放），不是净利润", ()),
    ("广告利润", "已录入的是每日利润 daily_profit 和 XMP AppsFlyer 利润 xmp_af_profit", ()),
    ("投放效果", "想看投放回报可以查 ROI（ug_roas），想看花费可以查 ug_spend", ()),
    ("投放表现", "想看投放回报可以查 ROI（ug_roas），想看花费可以查 ug_spend", ()),
    ("投放转化", "想看投放回报可以查 ROI（ug_roas），想看花费可以查 ug_spend", ()),
    ("女端流水", "相近的是女端收入 pwa_female_income", ()),
    ("消息流水", "相近的是消息收入 pwa_message_revenue", ()),
    ("广告流水", "相近的是广告收入 af_revenue", ()),
    ("礼包收入", "支付金额的 product_type 只有 subscription/coin/unknown，礼包没有单独口径", ()),
    ("点击率", "相近的是恋爱铃点击率 video_ring_ctr（不是通用点击率）", ()),
    ("ctr", "相近的是恋爱铃点击率 video_ring_ctr（不是通用点击率）", ()),
    ("注册用户数", "已录入的是累计注册用户数 user_total 和投放归因注册用户数 ug_register_uv", ()),
    ("注册数", "已录入的是累计注册用户数 user_total 和投放归因注册用户数 ug_register_uv", ()),
    ("成交额", "已录入的是支付成功金额 payment_amount（成交额口径不同）", ()),
    ("交易额", "已录入的是支付成功金额 payment_amount（交易额口径不同）", ()),
    ("成本", "已录入的是投放花费 ug_spend；成本口径需 owner 确认", ()),
    ("消耗", "已录入的是投放花费 ug_spend；消耗口径需 owner 确认", ()),
    ("rev", "请说明要总收入 payment_amount、通话收入 call_revenue 还是净营收 net_revenue", ()),
)

#: 模糊评价问法：没有指标别名、也没有可继承的上一轮指标时，先澄清指标，不执行。
_VAGUE_EVALUATION_RE = re.compile(
    r"还行吗|行不行|好不好|怎么样|如何|表现如何|给力吗|厉害吗|最赚钱|最挣钱|赚钱最多"
)
_TOP_N_RE = re.compile(
    r"\btop\s*\d+\b|\btop\s*[零〇一二两三四五六七八九十]+\b|前\s*\d+\s*名", re.IGNORECASE,
)
#: 「最赚钱」这类问法口径不唯一：收入还是利润、能不能按产品拆，必须先问清。
_PROFIT_VAGUE_RE = re.compile(r"最赚钱|最挣钱|赚钱最多")
#: 出现这些指标词根时，评价问法是在问一个已录入指标（「活跃怎么样」「收入好不好」），
#: 不能当成"没说指标"去澄清。
_METRIC_STEMS = (
    "活跃", "花费", "赚了多少", "退款", "roi", "订阅", "收入", "营收", "流水",
    "利润", "支付", "充值", "dau", "roas",
)

#: 跨模式已知的指标短语：当前模式没录入时，用来认出并列问法里**另一侧**的指标。
#: 「支付金额和退款金额分别是多少」在 MCS 里只有支付金额一张卡，另一半不能静默丢掉。
_CROSS_MODE_METRIC_PHRASES = (
    "支付金额", "支付流水", "支付笔数", "付费用户数", "付费人数", "付费金额", "充值金额",
    "退款金额", "退款笔数", "退款率", "退款用户数", "退款人数", "收入", "营收", "总收入",
    "流水", "花费", "投放花费", "投放", "利润", "每日利润", "毛利", "净利润",
    "通话收入", "通话金额", "通话流水", "DAU", "日活", "活跃用户数", "ROI", "ROAS",
    "投放ROI", "订阅收入", "女端收入", "消息收入", "广告收入", "女端流水", "消息流水",
    "广告流水", "客单价", "ARPPU", "ARPU", "消耗", "成本", "订单数", "笔数",
    "人数", "留存", "活跃", "新增用户", "安装量", "会员收入", "礼包收入",
    "平均通话时长",
)


def _ascii_phrase_in(phrase: str, haystack: str) -> bool:
    """英文指标词按字母边界匹配：`rev` 不能命中 `revenue`。中文按子串。"""
    needle = normalize_name(phrase)
    if not needle:
        return False
    if needle.isascii():
        return bool(name_boundary_re(needle).search(haystack))
    return needle in haystack


def _phrase_recorded(kb: MetricCatalog, phrase: str) -> bool:
    """当前模式里有没有一个与短语完全同名的指标/别名。"""
    needle = normalize_name(phrase)
    return any(
        normalize_name(alias) == needle
        for card in kb.cards
        for alias in [card.metric, *card.aliases]
    )


def _blocker_owner(
    kb: MetricCatalog, text: str, blocked_phrases: list[str],
) -> MetricCard | None:
    """拥有被遮住别名的专用卡（「消息流水」→ pwa_message_revenue）。"""
    needles = {normalize_name(phrase) for phrase in blocked_phrases}
    for card in kb.cards:
        for _start, _end, alias in kb.alias_occurrences(card, text):
            if alias in needles:
                return card
    return None


def _longer_alias_covers(kb: MetricCatalog, text: str, phrase: str) -> bool:
    """问句里的更长已录入别名是否把短语整个包住（「投放成本」包住「成本」）。"""
    needle = normalize_name(phrase)
    for card in kb.cards:
        for _start, _end, alias in kb.alias_occurrences(card, text):
            if len(alias) > len(needle) and needle in alias:
                return True
    return False


def _unrecorded_metric_error(text: str, kb: MetricCatalog) -> str:
    """命中已知未录入短语时给出澄清；命中已录入别名时不插手。"""
    haystack = normalize_name(text)
    for phrase, advice, qualifiers in _UNRECORDED_METRIC_PHRASES:
        if not _ascii_phrase_in(phrase, haystack):
            continue
        if any(normalize_name(qualifier) in haystack for qualifier in qualifiers):
            continue
        if _phrase_recorded(kb, phrase):
            continue
        # 「投放成本」「广告消耗」「视频环点击率」「投放注册数」里的短语是
        # 更长、更具体的已录入别名的一部分，不能按未录入拦下。
        if _longer_alias_covers(kb, text, phrase):
            continue
        if phrase == "转化率" and "女端" in haystack:
            advice = "女端消息回复率 female_reply_rate、视频接通率 video_connect_rate"
        label = (
            "知识库中相近的指标（当前 MCS 模式可能未收录）"
            if kb.mode == "mcs"
            else "已录入的相近指标"
        )
        return (
            f"「{phrase}」还没有录入当前模式，不能按其它指标代答；本次没有执行取数。"
            f"{label}：{advice}。"
            f"如果确实需要这个口径，请让口径 owner 补充指标卡片。"
        )
    return ""


#: 只说了怎么分组/怎么看，没有说指标（「按渠道拆」「按天看」）。
_DIMENSION_ONLY_RE = re.compile(
    r"^(?:按|分|拆|按着).{1,8}?(?:拆|分|看|拆开|分开)[吗呢?？]*$"
)
#: 只有动作或时间、没有指标的短问句（「看看支付」「昨天的」）。
_BARE_REQUEST_RE = re.compile(
    r"^(?:看看|看一下|查一下|查查|瞧瞧|瞅瞅).{0,8}$|"
    r"^(?:昨天|今天|前天|上周|本周|这周|这个月|上个月|近\d+天|最近\d+天)(?:的)?[呢吗?？]?$"
)


#: 「女端/男端」是业务侧限定词，不是产品名也不是平台值。支付/退款表没有性别
#: 字段，模型丢了限定词就会交付全平台合计；这些词出现而卡片本身不是该侧的
#: 指标时，必须澄清。
_SEGMENT_QUALIFIERS = (
    ("女端", ("pwa_", "female_", "fp_", "fw_", "call_"),
     "女端收入 pwa_female_income、消息收入 pwa_message_revenue、女端画像或通话收入"),
    ("女用户", ("pwa_", "female_", "fp_", "fw_", "call_"),
     "女端收入 pwa_female_income、消息收入 pwa_message_revenue、女端画像或通话收入"),
    ("男端", ("male_", "mp_"), "男端画像/消费指标（male_*/mp_*）"),
    ("男用户", ("male_", "mp_"), "男端画像/消费指标（male_*/mp_*）"),
)


def _segment_qualifier_error(text: str, card: MetricCard) -> str:
    # 「渠道为女端」里的女端是渠道取值，不是业务侧限定词；交给渠道字典校验。
    if re.search(r"渠道\s*(?:为|是|=)\s*女端", text):
        return ""
    for word, prefixes, advice in _SEGMENT_QUALIFIERS:
        if word not in text:
            continue
        if card.metric.startswith(prefixes):
            continue
        return (
            f"「{word}」是业务侧限定词，指标「{card.metric}」所在表没有这个维度；"
            f"本次没有执行取数。相近的是{advice}；请确认要查哪一个。"
        )
    return ""


_RAW_TABLE_TOKEN = re.compile(
    # 不能用 \b：中文也是 \w，「在unified_...」里汉字和 u 之间没有词边界。
    # 用「前一个非名字字符」消费式边界，避免另写一份 name_boundary_re 的 lookaround。
    r"(?:^|[^a-z0-9_])((?:dwd|dws|dim|ods|ads|unified|payhub|luncharity)_[a-z0-9_]+)",
    re.IGNORECASE,
)


_PAY_SOURCE_VALUES = frozenset({"ios", "android", "unified"})


def _pay_source_entity_filters(
    entity, card: MetricCard, question: str = "",
) -> dict[str, list[str]] | None:
    """ios/android/unified 是「支付来源」，不是 channel 字典里的值。

    真实问法「ios、android 和 unified 最近 30 天的退款金额」被模型填成
    entity.type=channel 时会报「业务字典里没有 ios（channel）」；卡片有
    pay_source 列时按支付来源过滤，只有 platform 列时才落 platform。
    """
    # unified 只存在于 pay_source（platform 没有这个值）。问句里出现
    # ios/android/unified 并列时，模型常把它填成 platform；按支付来源处理。
    explicit_pay_source = bool(
        re.search(r"pay[_ ]?source|支付来源|支付通道", question or "", re.I)
        or re.search(r"\bunified\b", question or "", re.I)
    )
    if entity is None and not explicit_pay_source:
        return None
    values = (
        entity.value if entity is not None and isinstance(entity.value, list)
        else [entity.value] if entity is not None
        else []
    )
    aliases = {"andriod": "android", "andro": "android", "安卓": "android", "苹果": "ios"}

    def tokens_in(text: str) -> list[str]:
        return [
            aliases.get(token.lower(), token.lower())
            for token in re.findall(r"ios|android|andriod|unified|安卓|苹果", text, re.I)
        ]

    tokens = tokens_in(" ".join(str(value) for value in values))
    if explicit_pay_source:
        tokens.extend(tokens_in(question or ""))
    if "unified" in (question or "").lower() or str(getattr(entity, "type", "")).lower() == "channel":
        # 模型常把整句「ios，andriod和unified」塞进一个 value，或把一部分放 filters；
        # 问句里出现 unified 时按整句提取全部支付来源。
        tokens.extend(tokens_in(question or ""))
    tokens = list(dict.fromkeys(tokens))
    if not tokens or not set(tokens) <= _PAY_SOURCE_VALUES:
        return None
    columns = {column.name.lower(): column.name for column in card.entity_columns}
    if "pay_source" in columns:
        return {columns["pay_source"]: tokens}
    if "platform" in columns and set(tokens) <= {"ios", "android"}:
        return {columns["platform"]: tokens}
    return None


_PAYMENT_CHANNEL_TABLES = frozenset({
    "dwd_trade_payment_di",
    "dwd_trade_refund_di",
})


def _payment_channel_entity_filters(entity, card: MetricCard, kb: MetricCatalog):
    """支付/退款卡上的「渠道」是收单机构，不是广告渠道。

    clink / onerway / waffo / apple pay / google pay 只存在于支付事实表的
    channel 列，和 channels.yaml 里的 Facebook/Google/TikTok 不是一套字典。
    在支付卡上按 payment_channel 字典解析，避免「业务字典里没有 clink（channel）」。
    """
    if entity is None or card.is_multi_table:
        return None
    table = str(card.source_table).replace("`", "").strip().lower().split(".")[-1]
    if table not in _PAYMENT_CHANNEL_TABLES:
        return None
    # 首步有时把 clink/onerway 填成 app；只要值能落到支付渠道字典就按渠道处理，
    # 落不下再退回 app/广告渠道解析。
    slot = EntitySlot(type="payment_channel", value=entity.value)
    try:
        return resolve_entity(slot, kb)
    except KnowledgeBaseError:
        return None


_RAW_PROVIDERS = {
    "usolvepay": "unified_payment_transactions",
    "payhub": "payhub_transactions / payhub_orders",
    "luncharity": "luncharity_payments",
}
_PAYMENT_METRIC_TABLES = frozenset({
    "dwd_trade_payment_di",
    "dwd_trade_refund_di",
    "dwd_trade_clink_settlement_di",
    "dwd_trade_onerway_settlement_di",
    "dwd_trade_waffo_settlement_di",
})


def _raw_provider_error(text: str, card: MetricCard) -> str:
    """只存在于原始表的 provider，别拿治理指标代答。

    DWD 支付/退款表的 channel 只有 apple pay / google pay / waffo / clink /
    onerway；USOLVEPAY、payhub、luncharity 这些只在原始同步表里。模型常把它们
    当 app 实体，最后报「业务字典里没有 USOLVEPAY（app）」——用户看不出是
    「没接入这个口径」，而不是名字写错。这里直接说清边界和去哪查。
    """
    if card.is_multi_table:
        return ""
    table = str(card.source_table).replace("`", "").strip().lower().split(".")[-1]
    if table not in _PAYMENT_METRIC_TABLES:
        return ""
    lowered = (text or "").lower()
    for provider, raw_table in _RAW_PROVIDERS.items():
        if provider in lowered:
            return (
                f"「{provider.upper()}」只存在于原始表 {raw_table}，没有纳入治理的"
                f"支付/退款指标卡片；DWD 支付表的 channel 只有 apple pay、google pay、"
                f"waffo、clink、onerway。请到数据平台直接查原始表，或换成已录入的渠道。"
            )
    return ""


def _foreign_table_error(text: str, card: MetricCard) -> str:
    """问题点名了卡片之外的真实表名：不能拿指标卡的结果去代答。

    「unified_payment_transactions 里 8 月 amount 合计」曾被路由到
    payment_amount（sitin 的支付明细表），生产上会返回一个看着正常的错数。
    点名的表不属于这张卡时澄清，不执行取数。
    """
    card_tables = {
        str(table).replace("`", "").lower().split(".")[-1] for table in card.tables
    }
    foreign = sorted(
        {match.group(1).lower() for match in _RAW_TABLE_TOKEN.finditer(text)} - card_tables
    )
    if not foreign:
        return ""
    return (
        f"你问的是原始表「{'、'.join(foreign)}」，当前取数只按指标卡片查询"
        f"（本次识别到的是「{card.metric}」），不能直接对任意表做聚合；"
        f"请改用指标名提问，或先确认这张表是否在知识库/指标卡里。本次没有执行取数。"
    )


def _vague_metric_error(text: str, kb: MetricCatalog) -> str:
    """评价/排名问法但没有指标证据时，先澄清指标（Top N 还要问排名对象）。"""
    has_alias = kb.match_by_alias_in_text(text) is not None
    if not has_alias and _DIMENSION_ONLY_RE.match(text):
        return (
            "这句话只说了怎么分组，没有说查哪个指标；本次没有执行取数。"
            "请补充指标，例如「昨天各渠道的支付金额」。"
        )
    if not has_alias and _BARE_REQUEST_RE.match(text):
        return (
            "这句话没有点名指标；本次没有执行取数。请说明是支付金额、支付笔数"
            "还是付费用户数，以及时间范围，例如「昨天的支付金额」。"
        )
    top_n = bool(_TOP_N_RE.search(text))
    if not (top_n or _VAGUE_EVALUATION_RE.search(text)):
        return ""
    if has_alias:
        return ""
    if kb.blocker_hits_in_text(text):
        return ""
    haystack = normalize_name(text)
    if any(normalize_name(stem) in haystack for stem in _METRIC_STEMS):
        return ""
    if top_n:
        if parse.rank_dimension_word(text):
            # 排名对象已经说了（「前2名的产品」）时交给后面的名次核对：
            # 它会判断排名对象和分组是否冲突，并给出更具体的澄清。
            return ""
        return (
            "这句话只说了要看前 N 名，没有说清要排哪个指标；本次没有执行取数。"
            "请补充指标和排名对象，例如「昨天支付金额前 10 的产品」。"
        )
    if _PROFIT_VAGUE_RE.search(text):
        # 「最赚钱」同时可能是收入或利润，而利润卡目前不支持按产品拆。
        return (
            "「最赚钱」要先确认口径：收入看 payment_amount，利润看 daily_profit"
            "（利润目前不支持按产品拆）。本次没有执行取数，请说明要查哪个指标、"
            "按什么维度排名，例如「昨天支付金额前 10 的产品」。"
        )
    return (
        "这句话是在问「怎么样/好不好」，但没有明确要查哪个指标；本次没有执行取数。"
        "请说明指标名，例如「昨天的支付金额」「近7天的 DAU」。"
    )


def _metrics_in_text(question: str, kb: MetricCatalog) -> tuple[str, list[tuple[int, int, MetricCard]]]:
    """原话里命中的指标卡，**按最长别名优先且互不重叠**。

    「净营收」「通话收入」这类长别名会先占住位置，短别名（「营收」「收入」）不再
    重复命中——否则一句单指标问题会被误判成两个指标。返回 (归一化文本, 命中列表)。
    被 `alias_blockers` 遮住的别名（「业务利润」里的「利润」）不算命中，遮罩与
    `MetricCatalog.match_by_alias_in_text` 共用同一份实现。

    独立的 `vs` 先换成顿号：它是英文连接词，紧贴中文别名时会让名字边界把
    「支付金额」「退款金额」的右侧判成词内字符（「支付金额vs退款金额」整句
    一个指标都识别不到，对比问法就静默只答一个数）。边界判断复用
    `name_boundary_re`（唯一实现，不另写一份正则）。偏移量以替换后的文本为准，
    调用方必须用本函数返回的文本继续切片。
    """
    haystack = normalize_name(question)
    if "vs" in haystack:
        haystack = name_boundary_re("vs").sub("、", haystack)
    matches: list[tuple[int, int, int, MetricCard]] = []
    for card in kb.cards:
        for start, end, _needle in kb.alias_occurrences(card, haystack, boundary=True):
            matches.append((end - start, start, end, card))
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


@dataclass(frozen=True)
class _ParallelTerm:
    """并列澄清里的一个词：`card` 为空表示命中了 blocker 的**未录入指标短语**。"""

    start: int
    end: int
    card: MetricCard | None = None
    phrase: str = ""


def _ratio_card_covers(cards: list[MetricCard], kb: MetricCatalog) -> bool:
    """是否存在一张派生比率卡，其分量覆盖了全部命中指标。

    「支付金额和退款金额的比例是多少」问的是 refund_rate（退款金额/支付金额），
    不是在并列取两个金额；这时不能按「两个独立指标」拒绝。
    """
    names = {card.metric for card in cards}
    if len(names) < 2:
        return False
    for candidate in kb.cards:
        if not candidate.is_multi_table:
            continue
        is_ratio = candidate.compute.is_ratio
        if is_ratio is None:
            is_ratio = "/" in candidate.compute.expression
        if not is_ratio:
            continue
        refs = {component.metric_ref for component in candidate.components}
        if names <= refs:
            return True
    return False


def _cross_mode_terms(
    haystack: str, terms: list[_ParallelTerm], kb: MetricCatalog,
) -> list[_ParallelTerm]:
    """只命中一个 term 时，用跨模式已知短语找出连接词另一侧的那个指标。

    当前模式可能只录入了半边指标（MCS 没有退款金额），此时不能静默只答
    已录入的那一个；另一侧以「未录入」短语进入澄清。与已命中卡片同名/同别名的
    短语跳过——那是同一个指标的不同叫法，不是第二个指标。
    """
    occupied = [(term.start, term.end) for term in terms]
    candidates: list[tuple[int, int, int, str]] = []
    for phrase in _CROSS_MODE_METRIC_PHRASES:
        if _phrase_recorded(kb, phrase):
            continue
        needle = normalize_name(phrase)
        if not needle:
            continue
        if needle.isascii():
            positions = [match.start() for match in name_boundary_re(needle).finditer(haystack)]
        else:
            positions = []
            start = 0
            while True:
                index = haystack.find(needle, start)
                if index < 0:
                    break
                positions.append(index)
                start = index + 1
        for position in positions:
            candidates.append((len(needle), position, position + len(needle), phrase))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    found: list[_ParallelTerm] = []
    for _length, start, end, phrase in candidates:
        if any(start < other_end and end > other_start for other_start, other_end in occupied):
            continue
        occupied.append((start, end))
        found.append(_ParallelTerm(start, end, card=None, phrase=phrase))
    return found


def _parallel_terms(question: str, kb: MetricCatalog) -> list[_ParallelTerm]:
    """并列问法里识别到的词（已录入的卡片 + 未录入的指标短语）。

    与「和/与/、」等连接词相邻、窗口不超过 24 字符的两个词才算并列。被 blocker
    遮住的短语（「业务利润」）不再落到 daily_profit，但必须作为「未录入」保留下来，
    不能删掉后静默只答另一个指标。当前模式只录入了一个指标时，另一侧用跨模式
    已知短语补齐（MCS「支付金额和退款金额分别是多少」）。
    """
    haystack, hits = _metrics_in_text(question, kb)
    terms = [_ParallelTerm(start, end, card=card) for start, end, card in hits]
    for start, end, phrase in kb.blocker_hits_in_text(haystack):
        # 与已命中别名重叠时以已命中的卡片为准（blocker 只遮它自己卡片的别名，
        # 正常不会重叠；这里只是防御）。
        if any(start < term.end and end > term.start for term in terms):
            continue
        terms.append(_ParallelTerm(start, end, card=None, phrase=phrase))
    if len(terms) <= 1:
        terms.extend(_cross_mode_terms(haystack, terms, kb))
    terms.sort(key=lambda term: term.start)
    if len(terms) < 2:
        return []
    recorded = [term.card for term in terms if term.card is not None]
    if _RATIO_QUESTION_RE.search(question) and _ratio_card_covers(recorded, kb):
        return []
    involved: list[_ParallelTerm] = []
    for previous, following in itertools.pairwise(terms):
        gap = haystack[previous.end:following.start]
        if len(gap) > 24 or re.search(r"[。；;！!？?]", gap):
            continue
        if not _PARALLEL_WORDS.search(gap):
            continue
        for term in (previous, following):
            if term not in involved:
                involved.append(term)
    return involved


def _parallel_metrics(question: str, kb: MetricCatalog) -> list[MetricCard]:
    """明确并列要求多个**独立指标**时，返回识别到的卡片；否则空列表。

    只看原话 + 当前模式的卡片/别名：用户说「支付金额和退款金额分别是多少」时，
    执行链路一次只能交付一个指标，必须在执行前说清并列出识别到的指标。
    未录入的指标短语不在这里返回（它们没有卡片），由 `_parallel_terms` 保留。
    """
    return [term.card for term in _parallel_terms(question, kb) if term.card is not None]


def _period_active_card(
    text: str, card: MetricCard, kb: MetricCatalog,
) -> MetricCard | None:
    """区间 + 「活跃用户数」但没说「日活/每天」→ 纠正到 mau。

    实测：「最近30天活跃用户数」会被模型选成 dau；dau 的区间语义是逐日序列，
    直接答会给出 30 行，而用户要的是一个区间去重值（30 天 MAU）。
    """
    if card.metric not in _DAU_METRICS or not _PERIOD_ACTIVE_RE.search(text or ""):
        return None
    lowered = (text or "").lower()
    if any(hint in lowered for hint in _DAILY_ACTIVE_HINTS):
        return None
    target = (
        "mau_global"
        if re.search(r"全球|全量|不限地区|不限国家", text or "")
        else "mau"
    )
    try:
        return kb.match_metric(target)
    except KnowledgeBaseError:
        return None


def _profit_composite_card(question: str, kb: MetricCatalog) -> MetricCard | None:
    """问句同时要收入、投放和「盈利/利润」时，返回 daily_profit。

    这不是并列两个指标：用户要的是三者相减后的复合指标。只在知识库确有
    daily_profit 时返回，避免在 MCS 等没有该卡的模式里凭空造指标。
    """
    if not _PROFIT_COMPOSITE_RE.search(question or ""):
        return None
    try:
        return kb.match_metric("daily_profit")
    except KnowledgeBaseError:
        return None


#: 明细/导出类问法：要的是「按表看原始行」，不是指标聚合。模型偶尔会把
#: 「导出…全部订单信息」映射成某个单表指标并执行一个无关的 SUM——那个数
#: 看着正常，却完全不是用户要的东西。这里做确定性识别，在执行前拒答。
#: 动词与名词组的间隔按**同一小句**放宽：脱敏长表名/业务限定会把「导出」和
#: 「完整字段的表格」拉开到 90 字符以上，固定窗口会漏掉这种同形态导出问法
#: （实测执行了无关的支付金额聚合）。表名长度和业务限定不作为独立依据，
#: 判定只看「导出动作 + 原始行对象」是否同句出现。
_EXPORT_DETAIL_RE = re.compile(
    r"(?:导出|下载|导一份|导成|导为|拉取|拉一份)[^。；;！!？?\n]*?"
    r"(?:明细|记录|订单|字段|全部信息|全部字段|全部数据|所有信息|所有字段|所有数据|"
    r"原始|表格|excel|csv|数据)",
    re.IGNORECASE,
)
#: 聚合诉求里混进的**原始行动词诉求**：「列出每条退款明细，再统计金额合计」
#: 是混合请求，必须澄清、零执行，不能只静默交付聚合结果。
_ROW_LISTING_RE = re.compile(
    r"(?:列出|列一下|给我列出)[^。；;！!？?\n]{0,12}?(?:明细|记录|字段|订单|数据)|"
    r"(?:每条|每一条|逐行)[^。；;！!？?\n]{0,10}?(?:明细|记录|字段|订单)",
    re.IGNORECASE,
)
_RAW_ROW_NOUN_RE = re.compile(
    r"(?:全部|所有)(?:的)?(?:字段|信息|数据|订单|记录)|"
    r"原始(?:数据|记录)|"
    r"明细(?:数据|记录|列表|表)|"
    r"明细\s*$",
    re.IGNORECASE,
)
#: 聚合诉求里混进的**原始行诉求**（不依赖动词位置）：「把所有字段都列出来，
#: 再统计金额合计」「请给我原始行，再统计退款金额合计」是混合请求，必须澄清、
#: 零执行，不能只静默交付聚合。「明细表」这类来源名词不算原始行诉求
#: （「请用退款明细表统计…」照常聚合），所以这里不含「明细」。
_RAW_ROW_MIX_RE = re.compile(
    r"(?:所有|全部|完整)(?:的)?(?:字段|信息|数据|内容)|"
    r"原始(?:行|数据|记录|明细)|返回原始",
    re.IGNORECASE,
)
_DETAIL_VERB_RE = re.compile(
    r"(?:查|看|列出|列一下|给我|要|拿|获取|导|下载|拉|发)(?:一下)?"
    r"[^，。；;！!？?\n]{0,8}?明细",
    re.IGNORECASE,
)
#: 「明细表」出现在**来源位置**（用/从/通过 X 明细表、X 明细表里）时，
#: 用户要的是该表上的度量：「用退款明细表查一下昨天的退款金额」是金额聚合，
#: 不能按导出明细拒掉。只和明确的度量对象（金额/笔数/行数…）一起生效，
#: 「用退款明细表导出」仍走导出分支，「查一下上个月的退款明细」仍是原始行。
_DETAIL_SOURCE_RE = re.compile(
    r"(?:用|使用|通过|从|在)[^。；;！!？?\n]{0,12}?明细表|明细表(?:里|中|里面)",
    re.IGNORECASE,
)
# 聚合诉求：「请用退款明细表统计昨天的退款金额合计」要的是确定聚合
# （退款金额合计），「明细表」只是来源名词——不能按导出明细拒掉。
# 只认明确的「聚合动词 + 度量对象」组合；「查一下上个月的退款明细」没有
# 这两个要素，仍是原始行诉求。导出类（导出/下载 + 明细…）不经过这里，
# 那种措辞就是导出请求，混合说法也先澄清、执行 0 次。
_AGGREGATE_VERB_RE = re.compile(
    r"统计|合计|汇总|求和|加总|计算|算一下|算算|算一算|一共|总共|总计|求一下",
)
_AGGREGATE_MEASURE_RE = re.compile(
    r"金额|总额|总金额|退款额|行数|笔数|条数|数量|个数|多少钱|多少条|多少笔|"
    r"多少单|多少行|多少个|收入|营收|退款率|人数|多少\s*$",
)


_EXTERNAL_SHEET_RE = re.compile(
    r"https?://[^\s]*feishu\.cn/(?:sheets|wiki|docx)/", re.IGNORECASE,
)


def _raw_detail_request(question: str) -> bool:
    """原话是不是在要「按表导出的明细 / 全部字段 / 原始记录」。

    只认明确的原始行诉求；「近7天各产品的退款率」这类聚合问法、以及卡片
    别名里带「明细关联」的指标名都不命中。「明细表/明细」作为**来源名词**
    出现、且原话有明确度量对象（「统计…金额合计」「…明细行数」「查一下…
    退款金额」）时也不是导出——要的是该表上的聚合结果，不是原始行。明确
    「列出/查每条明细」这类**原始行动词诉求**优先：即使同句混着「统计金额」，
    也是混合诉求，澄清且执行 0 次，不静默只交付聚合。
    """
    text = question or ""
    if _EXPORT_DETAIL_RE.search(text):
        # 导出/下载措辞本身就是导出请求；即使混着「统计金额」也先澄清（执行 0 次）。
        return True
    if _AGGREGATE_VERB_RE.search(text) and _AGGREGATE_MEASURE_RE.search(text):
        # 明确的聚合诉求优先于「明细表」这类来源名词，不能让它在执行前被误拒；
        # 但同句还带明确原始行诉求（「列出每条…明细」「把所有字段都列出来」
        # 「请给我原始行」）是混合诉求，澄清、零执行，不能只静默交付聚合。
        return bool(_ROW_LISTING_RE.search(text) or _RAW_ROW_MIX_RE.search(text))
    if _DETAIL_SOURCE_RE.search(text) and _AGGREGATE_MEASURE_RE.search(text):
        # 「用退款明细表查一下昨天的退款金额」：来源位置的「明细表」+ 明确度量
        # = 该表上的聚合，不是导出明细行；混合了原始行诉求时仍澄清、零执行。
        return bool(_ROW_LISTING_RE.search(text) or _RAW_ROW_MIX_RE.search(text))
    if _DETAIL_VERB_RE.search(text):
        # 「列出每条退款明细，再统计金额合计」：明确要原始行，混合诉求澄清、零执行。
        return True
    return bool(_RAW_ROW_NOUN_RE.search(text))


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


#: 平台描述里的通用英文词，不是取值。
_PLATFORM_DESC_NOISE = frozenset({"platform", "os", "app", "and", "or", "the", "is", "name"})


def _platform_field(card: MetricCard, kb: MetricCatalog) -> tuple[str, set[str]] | None:
    """当前卡片/表声明的平台字段及取值。没有平台字段返回 None。"""
    for column in card.entity_columns:
        text = f"{column.name} {column.desc} {' '.join(map(str, column.values))}".lower()
        if column.name.lower() in ("platform", "os") or "平台" in text:
            allowed = {str(value).strip().lower() for value in column.values}
            if not allowed:
                # 平台取值可能不止 ios/android（pc / IG / SNAPCHAT…），
                # 卡片描述里出现过的英文取值都要认。
                allowed = set(re.findall(r"[a-z]+", text)) - _PLATFORM_DESC_NOISE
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
            allowed = set(re.findall(r"[a-z]+", text)) - _PLATFORM_DESC_NOISE
            return column.name, allowed
    return None


def _platform_requirement(
    question: str, card: MetricCard, kb: MetricCatalog
) -> tuple[tuple[str, list[str]] | None, str]:
    """原话明确「只看 iOS / 仅安卓」时，返回 (平台字段, 取值)；无法确认时返回原因。

    普通「按平台看」不触发（那只是分组）；模型既没写进筛选、计划又为空时，
    代码不能静默查所有平台。
    """
    # 原话明确点名 pay_source 时，ios/android 是支付来源，不是用户主档平台；
    # 不能再按 platform 兜底（两者在真实数据里差 20%+）。
    if re.search(r"pay[_ ]?source|支付来源|支付通道|\bunified\b", question or "", re.I):
        return None, ""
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


# 全角→半角一对一归一化（括号、字母、数字、全角标点都在同一段映射里），
# 索引不变；极性与实体点名扫描先归一化再做，输入法括号/全角字母不再影响判定。
_FULLWIDTH_TO_HALFWIDTH = str.maketrans(
    "".join(chr(code) for code in range(0xFF01, 0xFF5F)),
    "".join(chr(code) for code in range(0x21, 0x7F)),
)
# 负向产品限定措辞：按构词语素原则判定而不是逐词枚举——「不 X」前缀、
# X除/X掉/X开/跳过等排除语素组合都属于排除口径。命中即不承接（澄清、零执行），
# 绝不反转成正向过滤。「筛选」是正向词，「筛掉/筛选掉」必须先整词判负，
# 不能被子串命中误判成只看该产品。裸「除/非」（省略式「除 X 外」）不放在
# 这个正则里判——prefix 截止到产品词之前，后行断言 `(?=[A-Za-z])` 永远
# 看不到产品首字符（「除haven」「非haven」因此漏判），改由 _tail_negative
# 按 token 扫描 tail 末尾字符、越过 prefix 看 gap 判定。
_NEGATIVE_CN_RE = re.compile(
    r"不(?:看|要|查|含|包含|包括|考虑|需要|想要|算)|"
    r"(?:排|删|刨|剔|去|移|清)除|"
    r"(?:删|拿|去|筛|刨|剔|丢|移|划)掉|筛(?:选)?掉|过滤掉|"
    r"除(?:了|去|掉|开|外)|"
    r"跳(?:过|掉|开)|忽略|"
    r"(?:之|以)外"
)
#: 裸「除/非」与产品词之间的「空白」统一按 Unicode 空白语义判定
#: （str.isspace 与正则 \s 同一口径）：全角空格 U+3000、不换行空格 U+00A0、
#: 宽窄空格 U+2002–U+2009、行/段分隔符 U+2028/U+2029、\f\v\r 都由该语义覆盖，
#: 不手写个别码点。U+200B 零宽空格不是 Unicode 空白（isspace 为 False），
#: 但复制粘贴的文本里实测会出现，单独并入同一判定。
def _is_bare_gap_space(char: str) -> bool:
    return char.isspace() or char == "\u200b"


#: 与空白同等待遇的间隙字符：左括号与小句断点（换行已在空白语义里）。
_BARE_GAP_PUNCT = "(，。,…;；?!"
# 裸「除/非」出现在**非 tail 末尾**位置时，保留旧的后行断言口径（标记后面
# 紧跟空白或拉丁字母才算排除），不因本轮 tail 扫描改判别的词；空白部分
# 统一为 \s（Unicode 空白语义）+ 零宽空格，与 _is_bare_gap_space 同一口径。
_BARE_LOOKAHEAD_RE = re.compile(r"[除非](?=[\s\u200b]|[A-Za-z])")


def _strip_bare_gap(text: str) -> str:
    """去掉两端的空白（Unicode 语义 + 零宽空格）与间隙标点，用于 gap 判定。"""
    start, end = 0, len(text)
    while start < end and (
        _is_bare_gap_space(text[start]) or text[start] in _BARE_GAP_PUNCT
    ):
        start += 1
    while end > start and (
        _is_bare_gap_space(text[end - 1]) or text[end - 1] in _BARE_GAP_PUNCT
    ):
        end -= 1
    return text[start:end]
#: 英文负向措辞按词根/同义介词整词匹配，避免误伤字典里的英文常用词
#: （between/season/wave/minutes）。exclude 系、omit 系、skip 系、
#: except/excepting、other than、apart from、not including、besides 都是排除口径。
_NEGATIVE_EN_RE = re.compile(
    r"\b(?:exclud(?:e|es|ed|ing)?|omit(?:s|ted|ting)?|skip(?:s|ped|ping)?|"
    r"except(?:ing|ed|s)?|without|besides|not)\b"
    r"|\bother\s+than\b|\bapart\s+from\b|\bnot\s+including\b"
)
# 正向产品选择措辞：只有这些语境下的字典命中才算「原话点名了产品」。
_POSITIVE_PRODUCT_MARKERS = (
    "只看", "只要", "只查", "就看", "就查", "仅看", "仅查", "仅限", "限定",
    "筛选", "单看", "单独看",
)
# 小句边界：语境判断只在本小句内进行——「排除 haven，只看 sitin」里上一小句的
# 否定词不能污染 sitin 的语境。全角括号已在 _mention_polarity 里先归一成半角，
# 所以这里不把括号当断点：「只看（haven）」与「只看(haven)」同一口径。
_CLAUSE_BREAKS_BEFORE = "。，,；;？！!?\n"
_CLAUSE_BREAKS_AFTER = "。，,；;？！!?\n"

#: 「上次…这次…」「看的是…现在看…」这类时序对比。当前小句里点名的产品才是
#: 本轮限定；过期小句里的产品不能带进来（否则「上次 haven，这次 sitin」会
#: 变成两个产品的并集，或者「看的是 haven，现在看 dora」整句不识别）。
_TEMPORAL_CURRENT_RE = re.compile(r"这次|现在|如今|目前|当前|这回|这一轮|这一次|今次")
_TEMPORAL_STALE_RE = re.compile(r"上次|上回|之前|以前|原来|原先|此前|上一轮|上一次")


def _temporal_current_start(text: str) -> int | None:
    """时序对比里「当前」小句的起点；不是时序对比就返回 None。

    只有同时出现当前时点词与过期时点词（或「看的是」这种回指）才算时序对比，
    普通「现在看各产品的退款率」不改变原有产品点名规则。
    """
    matches = list(_TEMPORAL_CURRENT_RE.finditer(text))
    if not matches:
        return None
    if not _TEMPORAL_STALE_RE.search(text) and "看的是" not in text:
        return None
    return matches[-1].start()


def _tail_negative(tail: str, gap: str = "") -> bool:
    """归一化后按 token 扫描判定 tail 末尾的负向语境。

    tail 末尾的完整词是负向语素组合（排除/除了/筛掉…）或英文词根
    （exclude/omit/…）即负向；裸「除/非」单字结尾时，还要看它与产品词
    之间的 gap 是否只有空白/左括号/小句断点——紧贴产品词才算省略式
    「除 X 外」，不能把「非常/除以/除法」这类构词误判成排除。
    空白按 _is_bare_gap_space 的 Unicode 语义 + 零宽空格判定。
    """
    stripped = _strip_bare_gap(tail)
    if not stripped:
        return False
    cn = _NEGATIVE_CN_RE.search(stripped)
    if cn is not None and cn.end() == len(stripped):
        return True
    en = _NEGATIVE_EN_RE.search(stripped)
    if en is not None and en.end() == len(stripped):
        return True
    if stripped.endswith(("除", "非")):
        return not _strip_bare_gap(gap)
    return False


def _mention_polarity(text: str, start: int, end: int) -> str:
    """产品词在它所在小句里是正向选择、负向排除，还是普通提及。

    「只看 haven」正向；「排除 haven」「筛选掉 haven」「except haven」负向；
    「refund rate between apps」里的 between 只是介词，没有选择语境——
    返回空串表示这次命中不构成产品点名。词典里的英文常用词
    （between/season/wave/minutes…）只有靠这种语境判断才不会在介词/量词
    位置被误当产品筛成 0 行或冒充单产品。

    判定前先把全角字符一对一归一成半角（括号/字母/标点，索引不变），
    所以「除（haven）」「非（haven）」与 ASCII 写法同一口径；裸「除/非」
    紧贴产品词按 token 扫描 tail 末尾字符判定，不再依赖看不到产品首字符的
    后行断言。
    """
    text = text.translate(_FULLWIDTH_TO_HALFWIDTH)
    prefix = text[max(0, start - 20):start]
    cuts = [prefix.rfind(character) for character in _CLAUSE_BREAKS_BEFORE]
    cut = max(cuts)
    if cut >= 0:
        # 「除了，haven」「只看，haven」这类标点把语境词与产品隔开时，断点前
        # 紧邻的语境词仍属本产品：负向、正向对称回判，不能因为被标点切掉就
        # 判成普通提及。
        tail = prefix[:cut].rstrip()
        if _tail_negative(tail, prefix[cut:]):
            return "negative"
        if tail.endswith(_POSITIVE_PRODUCT_MARKERS):
            return "positive"
        prefix = prefix[cut + 1:]
    suffix = text[end:end + 12]
    cuts = [
        index for index in (suffix.find(character) for character in _CLAUSE_BREAKS_AFTER)
        if index >= 0
    ]
    if cuts:
        suffix = suffix[:min(cuts)]
    if _NEGATIVE_CN_RE.search(prefix) or _NEGATIVE_CN_RE.search(suffix):
        return "negative"
    if _NEGATIVE_EN_RE.search(prefix) or _NEGATIVE_EN_RE.search(suffix):
        return "negative"
    if _BARE_LOOKAHEAD_RE.search(prefix) or _BARE_LOOKAHEAD_RE.search(suffix):
        return "negative"
    if _tail_negative(prefix):
        return "negative"
    if any(marker in prefix for marker in _POSITIVE_PRODUCT_MARKERS):
        return "positive"
    if "的" in suffix:
        return "positive"
    return ""


def _canonical_app_name(kb: MetricCatalog, value: object) -> str:
    """把实体槽位值归一到字典条目名：原话「haven」与槽位「Haven」是同一个产品，
    不能因为大小写差异误报冲突。与后续实体解析（src/entity.py）用同一份字典。
    """
    try:
        return kb.resolve_entity("app", str(value).strip()).key.lower()
    except KnowledgeBaseError:
        return str(value).strip().lower()


#: 明确要求「全部产品 / 取消产品筛选」的措辞。只有这些才算取消限定——
#: 「近7天各产品的退款率」里的「各产品」是分组，不是取消筛选，
#: 未识别的说法不能一律当全量。
_PRODUCT_CANCEL_RE = re.compile(
    r"所有(?:的)?(?:产品|应用|app\b)|全部(?:的)?(?:产品|应用|app\b)|"
    r"不限(?:定|制)?(?:产品|应用|app\b)|"
    r"取消产品筛选|去掉产品筛选|清除产品筛选|撤销产品筛选|"
    r"不(?:要|做|设)产品筛选",
    re.IGNORECASE,
)
#: 对「全部产品」的字面否定：「这次不是所有产品都看 / 不看所有产品」。
#: 它既不是取消产品筛选，也不是点名某个产品——否定全部又没给范围时澄清。
_NEGATED_ALL_PRODUCTS_RE = re.compile(
    r"不(?:是|看|查|要|含)(?:所有|全部)(?:的)?(?:产品|应用|app\b)|"
    r"并非(?:所有|全部)(?:的)?(?:产品|应用|app\b)|"
    r"(?:所有|全部)(?:产品|应用|app\b)(?:都)?不(?:看|要|查)",
    re.IGNORECASE,
)


def _explicit_all_products(text: str, temporal_start: int | None) -> bool:
    """当前小句里明确要求「所有产品 / 取消产品筛选」。

    只认**正向明确**且带产品名词的措辞：裸「不限」不命中（「平台不限」是平台
    限定，不能因此放宽产品筛选）。时序对比（「上次…这次…」）时只看当前小句：
    「上次看了所有产品，这次只看 haven」的「所有产品」在过期小句里，不算取消
    本轮的产品限定。
    """
    for match in _PRODUCT_CANCEL_RE.finditer(text):
        if temporal_start is None or match.start() >= temporal_start:
            return True
    return False


def _explicit_negated_all(text: str, temporal_start: int | None) -> bool:
    """当前小句里字面否定了「所有产品 / 全部产品」且没给具体范围。"""
    for match in _NEGATED_ALL_PRODUCTS_RE.finditer(text):
        if temporal_start is None or match.start() >= temporal_start:
            return True
    return False


def _explicit_product_requirement(
    question: str, card: MetricCard, kb: MetricCatalog, intent: Intent,
) -> tuple[list[str] | None, str]:
    """原话点名了产品、模型的槽位却没带上时，按业务字典补回实体；冲突返回原因。

    模型漏掉「只看 haven」里的产品限定时，编译出来的 SQL 照样语法正确、数字
    看着正常，只是覆盖面是全平台——界面上完全看不出这不是用户要的数。所以像
    平台限定一样，执行前用原话与业务字典核对。两个方向都只认**有语境的**点名：

    - 正向选择语境（「只看/只要 haven」「haven 的…」）才补成规范 entity；
      介词或普通提及（「refund rate between apps」里的 between）不命中，
      照常返回全平台结果——否则字典里的英文常用词会被筛成 0 行或冒充单产品。
    - 负向措辞（排除/除了/不含/剔除…）不是正向选择，本轮不承接：明确澄清
      且零执行，绝不反转成 `app_name = 'haven'`。
    - 卡片没有（或没通过）产品维度核对时同样不能静默：原话明确点名了产品、
      这张卡却按产品筛不了，按设计 §4 在执行前澄清/拒绝且零执行，不能把
      全平台数当成「只看 haven」的答案。此时不分槽位漏填还是已给——
      先认出原话点名，两分支同一拒绝。

    时序对比（「上次…这次…」）按当前小句判定：

    - **负向限定只看当前小句**。「上次排除 haven，这次只看 sitin」的「排除
      haven」是历史口径，不能拦下当前明确的选择；「这次排除 haven」仍在当前
      小句，照常拒绝且零执行。
    - **当前小句明确「所有产品 / 取消产品筛选」时**，覆盖模型槽位与历史继承：
      清掉实体按全部产品查（模型已有上轮 haven 也不能把它带回来）。同时出现
      当前点名或当前排除时是冲突，澄清且零执行——不把所有未识别说法当全量。

    模型槽位已带实体时不再补，但两套限定必须一致（按字典条目归一后比较），
    不一致明确拒绝。已确认的 conditions 不经过这里（存量参数为准）。
    """
    if not card.is_multi_table:
        return None, ""
    support = multitable.product_capability(card, kb)
    text = (question or "").lower().translate(_FULLWIDTH_TO_HALFWIDTH)
    temporal_start = _temporal_current_start(text)
    mentioned: list[str] = []
    current_mentioned: list[str] = []
    negative: list[str] = []
    mentioned_anywhere: set[str] = set()
    _, entries = load_entities("app")
    for entry in entries:
        # 同一产品可能被多次提及（「haven 之前看过了，这次排除 haven」）：
        # 只取首次匹配会把后文的明确排除丢掉，静默返回被排除的产品。收集**全部**
        # 匹配位置、逐个按各自小句语境判定；任何一次明确排除都整句澄清、零执行，
        # 正负冲突也随同澄清（负向语境优先于正向补回）。
        positions: set[tuple[int, int]] = set()
        for term in {entry.key.lower(), str(entry.value or "").lower()}:
            if not term:
                continue
            positions.update(
                (match.start(), match.end())
                for match in name_boundary_re(term).finditer(text)
            )
        for start, end in positions:
            mentioned_anywhere.add(entry.key)
            polarity = _mention_polarity(text, start, end)
            in_current_clause = temporal_start is None or start >= temporal_start
            if polarity == "negative" and in_current_clause:
                # 过期小句里的排除是历史口径（「上次排除 haven」），不拦截当前选择。
                negative.append(entry.key)
            elif temporal_start is not None and in_current_clause:
                # 当前小句里的产品（「现在看 dora」「这次 sitin」）不一定带
                # 「只看」这类标记，但时序对比已经说明它是本轮的选择。
                current_mentioned.append(entry.key)
            elif polarity == "positive":
                mentioned.append(entry.key)
    if temporal_start is not None and current_mentioned:
        # 过期小句里的产品不并入本轮实体；只承接当前点名。
        mentioned = current_mentioned
    negated_all = _explicit_negated_all(text, temporal_start)
    if negated_all:
        # 「这次不是所有产品都看 / 不看所有产品」：字面否定不是扩大范围。
        # 没给具体范围就澄清、零执行；当前小句另行点名产品时按点名走——
        # 否定句里的「所有产品」也不是正向取消筛选，不能拿去和点名判冲突。
        current_selection = current_mentioned if temporal_start is not None else mentioned
        if not current_selection:
            return None, (
                "原话否定了「所有产品/全部产品」但没有给出要查的具体范围，"
                "无法确认按什么产品查；请直接说明要查哪些产品（例如「只看 sitin」），"
                "本次没有执行取数。"
            )
    if not negated_all and _explicit_all_products(text, temporal_start):
        # 冲突检查只看**当轮**的点名与排除：时序对比时过期小句里的 haven 是
        # 历史口径（「上次只看 haven，这次看所有产品」的 haven 不构成矛盾），
        # 不能把明确的全部范围拒成「矛盾」。当前小句同时点名/排除才算冲突。
        current_selection = current_mentioned if temporal_start is not None else mentioned
        if negative:
            negative = list(dict.fromkeys(negative))
            return None, (
                "这句话一边对产品用「排除/不要/除了/不含/剔除」这类负向限定"
                f"（{'、'.join(negative)}），一边又说全部产品/取消产品筛选，"
                "两者冲突，无法确认要按什么范围查；请只保留一种说法，本次没有执行取数。"
            )
        if current_selection:
            return None, (
                "这句话既点名了产品"
                f"「{'、'.join(dict.fromkeys(current_selection))}」，"
                "又说全部产品/取消产品筛选，两者冲突，无法确认要按什么范围查；"
                "请只保留一种说法，本次没有执行取数。"
            )
        # 明确「所有产品/取消产品筛选」：模型槽位（含上一轮继承的实体）和
        # 历史产品限定都不能覆盖当前明确的全部范围。清掉实体按全部产品查，
        # 顺手摘掉计划里带进来的产品筛选（同样属于历史/模型值，不是本轮提交）。
        if intent.plan and intent.plan.filters:
            intent.plan.filters = [
                item for item in intent.plan.filters
                if str(item.column).strip().lower() != multitable.PRODUCT_DIMENSION
            ]
        intent.entity = None
        return [], ""
    if negative:
        negative = list(dict.fromkeys(negative))
        return None, (
            f"原话对产品「{'、'.join(negative)}」用了「排除/不要/除了/不含/剔除」"
            "这类负向限定；本轮只接受正向产品选择，无法承接，也没有执行取数。"
            "请直接说明要看哪些产品，例如「只看 sitin」。"
        )
    if not mentioned:
        return None, ""
    if not support.enabled:
        if support.declared:
            reason = f"产品维度声明未通过核对：{support.reason}"
        else:
            reason = "没有声明可用的产品维度（app_name）"
        return None, (
            f"原话点名了产品「{'、'.join(mentioned)}」，但指标「{card.metric}」"
            f"{reason}，无法按产品筛选；请去掉产品限定，或换一张带产品维度的指标。"
        )
    mentioned = list(dict.fromkeys(mentioned))
    entity = intent.entity
    if entity is not None and entity.value:
        if (entity.type or "app").strip().lower() != "app":
            return None, (
                f"原话点名了产品「{'、'.join(mentioned)}」，但解析到的实体是"
                f"「{entity.type}」类型，两者对不上；请重新说明要按哪个产品查。"
            )
        values = entity.value if isinstance(entity.value, list) else [entity.value]
        current = [_canonical_app_name(kb, value) for value in values if str(value).strip()]
        if set(current) != set(mentioned):
            if negated_all:
                # 否定全量且原话点名了具体范围时，点名的产品就是本轮权威范围：
                # 槽位（含上一轮继承的历史值）覆盖成原话点名——「这次不是所有
                # 产品都看，只看 sitin」首步还填 haven 是已淘汰的槽位，不能拦下
                # 当前明确的选择。
                intent.entity = EntitySlot(
                    type="app", value=mentioned[0] if len(mentioned) == 1 else mentioned
                )
                return mentioned, ""
            if temporal_start is not None and current_mentioned:
                # 模型槽位只带原话里出现过的产品时（过期小句的历史值/当前点名），
                # 当前明确的选择覆盖槽位——「上次排除 haven，这次只看 sitin」首步
                # 还填 haven 是已淘汰的历史槽位，不能拦下当前选择。带出原话
                # **未知**的产品才说明模型另有所指，澄清且零执行。
                if set(current) <= mentioned_anywhere:
                    intent.entity = EntitySlot(
                        type="app", value=mentioned[0] if len(mentioned) == 1 else mentioned
                    )
                    return mentioned, ""
                return None, (
                    "这句话用「上次…这次/现在…」给了两套产品限定：已识别的是"
                    f"「{'、'.join(current)}」，当前点名的是「{'、'.join(mentioned)}」。"
                    "过期小句里的产品不会带入本轮，请只保留当前这一套产品限定。"
                )
            return None, (
                "同一句话给两套不一致的产品限定：已识别的是"
                f"「{'、'.join(current)}」，原话点名的是「{'、'.join(mentioned)}」。"
                "请只保留一套。"
            )
        return None, ""
    intent.entity = EntitySlot(
        type="app", value=mentioned[0] if len(mentioned) == 1 else mentioned
    )
    return mentioned, ""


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


def _longest_alias_hit(card: MetricCard, text: str, kb: MetricCatalog) -> int:
    """卡片在问句里命中的**最长**别名长度（归一化后）。

    别名有重叠（`退款` 与 `退款记录`）时，更长的那条更具体；模型选到短别名
    所属的卡、而问句里有另一张卡的长别名命中时，按契约应该纠正到更具体的那张。
    被 `alias_blockers` 遮住的命中（「业务利润」里的「利润」）不算——否则
    「业务利润」会被当成 daily_profit 的独立命中，把澄清又拉回错卡。
    """
    return max(
        (end - start for start, end, _needle in kb.alias_occurrences(card, text)),
        default=0,
    )


#: 明确的金额诉求：「退了多少钱 / 金额合计 / 总额」等。别名契约纠正前要拿它
#: 对照——「退款记录」这类名词出现在来源/上下文位置时，不能覆盖用户明确的
#: 金额度量诉求（「昨天退款记录一共退了多少钱」要的是金额，不是笔数）。
#: 「金额」本身只是度量名词（「退款金额」是金额卡的名字），**不带诉求后缀
#: 就不算金额诉求**：尾组必须是必选的——之前写成可选的，裸「金额」也会命中，
#: 于是「退款记录里金额大于10的有多少」里的阈值定语被当成金额诉求，
#: 把模型正确选的笔数卡静默纠正成金额卡（COUNT=1 变 SUM=50，错数）。
_MONEY_REQUEST_RE = re.compile(
    r"多少(?:钱|金额|美元|美金|块钱)|金额(?:合计|总共|一共|总和|是多少|多少|为多少)"
    r"|总额|总金额|总退款|退款总额|退了(?:多少)?钱|一共退了",
)
#: 明确的笔数诉求：「多少条 / 几笔 / 行数 / 条数」等。对称护栏——「统计退款
#: 明细行数」里「退款」是金额卡的短别名，但用户明确要的是行数（笔数口径），
#: 不能用来源名词把正确的笔数选择纠正成金额。注意「一条退款记录都没有」里
#: 的「一条」不是这里的诉求标记，那类问法仍走既有的长别名纠正。
#: 裸「有多少」（后面没有名词）也是笔数诉求——「金额大于10的有多少」问的是
#: 条数，不是金额；但「有多少钱 / 有多少金额」仍属金额诉求（否定环视）。
_COUNT_REQUEST_RE = re.compile(
    r"多少(?:条|笔|单|行|个|次|记录)|几(?:条|笔|单|行|个|次|记录)|条数|笔数|单数|行数|"
    r"记录数|数量|个数|有多少(?!钱|金额|美元|美金|块钱)",
)
#: 金额名词紧贴「有多少」（「退款金额有多少」「退款总额有多少」）是金额诉求——
#: 金额名词是疑问的对象，不是筛选词。中间只允许「合计/总共/一共/总和」这类
#: 总括词；「金额大于10的有多少」里金额后面跟比较词，「有多少」问的是条数，
#: 不在这里命中。后缀「多少钱/多少金额」已由 `_MONEY_REQUEST_RE` 的否定环视
#: 覆盖，这里只管前置名词。
_MONEY_NOUN_BARE_HOW_MANY_RE = re.compile(
    r"(?:金额|总额|总金额|退款额)(?:合计|总共|一共|总和)?有多少",
)
#: `_COUNT_REQUEST_RE` 去掉裸「有多少」的版本：金额名词紧贴「有多少」时，
#: 那处「有多少」改判金额，「多少条/几笔」等明确笔数标记仍各自生效。
_EXPLICIT_COUNT_REQUEST_RE = re.compile(
    r"多少(?:条|笔|单|行|个|次|记录)|几(?:条|笔|单|行|个|次|记录)|条数|笔数|单数|行数|"
    r"记录数|数量|个数",
)


def _money_count_signals(text: str) -> tuple[bool, bool]:
    """同一句话里的 (金额诉求, 笔数诉求)，两处信号由同一套规则判定。

    金额名词紧贴「有多少」（「退款金额有多少」）算金额诉求，该处「有多少」
    不再算笔数诉求；「金额大于10的有多少」里金额是筛选词、不紧贴，「有多少」
    仍算笔数诉求。两诉求由不同标记分别触发时可能同时为真（「退款金额有多少条」），
    调用方在无法判定时澄清且执行 0 次。
    """
    money_request = bool(_MONEY_REQUEST_RE.search(text))
    if _MONEY_NOUN_BARE_HOW_MANY_RE.search(text):
        return True, bool(_EXPLICIT_COUNT_REQUEST_RE.search(text))
    return money_request, bool(_COUNT_REQUEST_RE.search(text))


#: 单笔金额阈值：「退款记录里金额大于10的有多少记录」。金额在这里是明细行筛选，
#: 不是度量诉求——模型漏填阈值时 COUNT 会返回无阈值的笔数，看着正常但数不对，
#: 必须由代码补进受限参数或核对旧入口 SQL 真的兑现了谓词。阈值支持纯数字、
#: 千分位（10,000）、万/亿单位（1万、1.5万）与中文数字（十、一万、十万）
#: 等常见写法；「金额+比较词」出现但数值无法确定时，调用方澄清且执行 0 次。
#: 下界（大于/不小于）、上界（小于/不超过）、后缀（在10以上/以下）和区间
#: （在3到10之间）是同一套诉求的不同形态，区间按两个比较项（>= 下界、
#: <= 上界）落实——「大于1且小于2」这类并列条件必须两个谓词同时生效。
#: 等值（等于/!=）同样按原话进阈值组：阈值组存在时整组覆盖同一筛选槽，
#: 「大于10且等于93.2938」的等值不能被静默丢掉，否则返回的是只按
#: 大于10 的错误合计。
#: 比较符交替顺序刻意把「大于等于/小于等于」放在「大于/小于」前面：
#: 正则 alternation 先命中者胜，反了会把「小于等于」截成「小于」；
#: 「不等于」排在「等于」前面同理。
_AMOUNT_ITEM_RE = re.compile(
    r"(?:(?P<anchor>金额)\s*)?"
    r"(?P<op>!=|=|>=|<=|>|<|不等于|等于|大于等于|不小于|不少于|不低于|"
    r"小于等于|不超过|不大于|不多于|"
    r"大于|超过|高于|多于|小于|低于|不到|不足)"
    r"\s*(?P<num>[0-9零一二两三四五六七八九十百千万亿,.\s]+)"
)
#: 「金额在10以上」的后缀形态：数值在前、方向词在后。
_AMOUNT_SUFFIX_RE = re.compile(
    r"金额\s*在\s*(?P<num>[0-9零一二两三四五六七八九十百千万亿,.\s]+?)"
    r"\s*(?P<op>以上|及以上|之上|以下|及以下|之下)"
)
#: 「金额在3到10之间」的区间形态：两个边界按 >= 下界、<= 上界 落实。
_AMOUNT_RANGE_RE = re.compile(
    r"金额\s*在\s*(?P<lo>[0-9零一二两三四五六七八九十百千万亿,.\s]+?)"
    r"\s*(?:到|至|~|～|—|–|－|-)\s*"
    r"(?P<hi>[0-9零一二两三四五六七八九十百千万亿,.\s]+?)\s*(?:之间|以内|内)"
)
#: 两个并列阈值之间的连接词：「大于1且小于2」的第二项没有「金额」前缀，
#: 只有中间是纯连接词时才并入同一份金额条件，不能把句子别处的比较拉进来。
_AMOUNT_CONJUNCTION_GAP = re.compile(r"^[\s,，、]*(?:且|并且|和|同时|以及|还有|也)[\s,，、]*$")
#: 「大于 3 或小于 10」这类用「或」连接的金额条件：当前取数只支持 AND，
#: 两个条件都要同时满足。当 AND 执行是静默错数（0 笔）、只留一边同样是——
#: 由调用方澄清并执行 0 次。
_AMOUNT_OR_MARKER = "__amount_or__"
#: 「金额+比较词」出现但后面没有能解析的数值（「金额大于几万」「金额在多少以上」）——
#: 阈值没法兑现时宁可澄清，也不能执行无阈值查询把 1 笔当成带阈值的答案。
_AMOUNT_COMPARISON_HINT_RE = re.compile(
    r"金额\s*(?:大于|超过|高于|多于|不小于|不少于|不低于|大于等于|>=|>"
    r"|小于|低于|不到|不足|小于等于|不超过|不大于|不多于|<=|<)"
    r"|金额\s*在[^。；;！!？?\n]{0,10}?(?:以上|及以上|之上|以下|及以下|之下|之间|以内)"
)
_CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_BIG_UNITS = {"万": 10000, "亿": 100000000}


def _parse_cn_integer(token: str) -> float | None:
    """解析中文整数：「十」=10、「一万」=10000、「十万」=100000、
    「一万五」=15000（万后无单位的单个数字是千位口语）、「一万零五」=10005。
    无法解析返回 None。"""
    total = 0.0
    section = 0.0
    pending = 0.0
    seen_digit = False
    zero_after_big = False
    for char in token:
        if char == "零":
            # 「零」在数字表里但语义是占位：不能进 pending（否则「一万零五」
            # 会走千位口语分支变成 15000）。
            if total:
                zero_after_big = True
            pending = 0.0
        elif char in _CN_DIGITS:
            pending = float(_CN_DIGITS[char])
            seen_digit = True
        elif char in _CN_SMALL_UNITS:
            section += (pending or 1.0) * _CN_SMALL_UNITS[char]
            pending = 0.0
        elif char in _CN_BIG_UNITS:
            total += (section + pending) * _CN_BIG_UNITS[char]
            section = 0.0
            pending = 0.0
        else:
            return None
    if not seen_digit and not section and not total:
        return None
    if section == 0 and pending and total and not zero_after_big:
        return total + pending * 1000
    return total + section + pending


def _parse_amount_threshold_value(token: str) -> float | None:
    """把阈值写法解析成数值：1万→10000、10,000→10000、一万→10000、十→10。"""
    token = token.strip().replace(" ", "")
    if not token:
        return None
    ascii_match = re.fullmatch(
        r"(?P<int>\d[\d,]*)(?P<frac>\.\d+)?(?P<unit>[万亿])?"
        r"(?P<tail>[0-9零一二两三四五六七八九])?",
        token,
    )
    if ascii_match:
        digits = ascii_match.group("int").replace(",", "")
        if not re.fullmatch(r"\d+", digits):
            return None
        value = float(digits) + (
            float(ascii_match.group("frac")) if ascii_match.group("frac") else 0.0
        )
        unit = ascii_match.group("unit")
        if unit:
            value *= 10000 if unit == "万" else 100000000
        tail = ascii_match.group("tail")
        if tail:
            # 「1万5」=15000：万后无单位的单个数字是千位口语。
            # 先查中文数字表再试阿拉伯数字——`_CN_DIGITS.get(tail, int(tail))`
            # 的默认参数会提前求值 `int("五")`，直接抛 ValueError。
            tail_value = _CN_DIGITS.get(tail)
            if tail_value is None and tail.isdigit():
                tail_value = int(tail)
            if tail_value is None:
                return None
            value += tail_value * (1000 if unit == "万" else 10000000)
        return value
    return _parse_cn_integer(token)


def _decimal_threshold_text(value) -> str:
    """阈值写成 SQL 十进制字面量的形态（整数不带小数点、不进科学计数法）。

    `:g` 会把 1000000 写成 `1e+06`，与 SQL 里按原话数值写出的 `1000000`
    对不上——护栏片段 token 级核对永不匹配，「金额大于100万」两模式 0 执行、
    用户看到的却是「SQL 校验未通过」。小数用最短往返十进制（repr）。
    """
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int):
        return str(value)
    return repr(float(value))


def _amount_threshold_items(text: str) -> list[tuple[str, float]] | str | None:
    """从原话里收集全部单笔金额阈值，返回 [(比较符, 阈值), …]，按出现顺序。

    三种形态共用同一套解析：
      - 普通比较（`金额大于1`、`金额小于2`、`金额等于5`）：有「金额」前缀，
        或与上一个已接受的比较之间只有连接词（「大于1**且**小于2」的第二项）；
      - 后缀（`金额在10以上` / `在10以下`）：数值在前、方向词在后；
      - 区间（`金额在3到10之间`）：按 `>= 3` 与 `<= 10` 两个比较项落实。

    两个金额条件之间出现「或」（`大于3或小于10`）时返回 `_AMOUNT_OR_MARKER`。
    阈值数值解析失败返回 None——调用方必须澄清且执行 0 次，不能执行一个
    没有谓词的查询把无阈值结果当答案。
    """
    text = (text or "").translate(_FULLWIDTH_TO_HALFWIDTH)
    candidates: list[tuple[int, int, str, bool, str | float]] = []
    range_span: tuple[int, int] | None = None

    range_match = _AMOUNT_RANGE_RE.search(text)
    if range_match is not None:
        lo = _parse_amount_threshold_value(range_match.group("lo"))
        hi = _parse_amount_threshold_value(range_match.group("hi"))
        if lo is None or hi is None:
            return None
        range_span = (range_match.start(), range_match.end())
        candidates.append((range_match.start(), range_match.end(), ">=", True, lo))
        candidates.append((range_match.start(), range_match.end(), "<=", True, hi))
    for match in _AMOUNT_SUFFIX_RE.finditer(text):
        if range_span is not None and range_span[0] <= match.start() < range_span[1]:
            continue
        candidates.append((
            match.start(), match.end(),
            ">=" if match.group("op") in ("以上", "及以上", "之上") else "<=",
            True, match.group("num"),
        ))
    item_ops = {
        "=": "=", "等于": "=", "!=": "!=", "不等于": "!=",
        ">": ">", "大于": ">", "超过": ">", "高于": ">", "多于": ">",
        ">=": ">=", "大于等于": ">=", "不小于": ">=", "不少于": ">=", "不低于": ">=",
        "<": "<", "小于": "<", "低于": "<", "不到": "<", "不足": "<",
        "<=": "<=", "小于等于": "<=", "不超过": "<=", "不大于": "<=", "不多于": "<=",
    }
    for match in _AMOUNT_ITEM_RE.finditer(text):
        if range_span is not None and range_span[0] <= match.start() < range_span[1]:
            continue
        candidates.append((
            match.start(), match.end(), item_ops[match.group("op")],
            bool(match.group("anchor")), match.group("num"),
        ))

    items: list[tuple[str, float]] = []
    last_end: int | None = None
    for start, end, op, anchored, token in sorted(candidates, key=lambda item: item[0]):
        if last_end is not None and "或" in text[last_end:start]:
            # 两个金额条件之间出现「或」：既不能静默当 AND 执行，也不能只留
            # 一边——调用方必须澄清且执行 0 次。
            return _AMOUNT_OR_MARKER
        if not anchored and (
            last_end is None or not _AMOUNT_CONJUNCTION_GAP.fullmatch(text[last_end:start])
        ):
            # 没有「金额」前缀的比较：只有紧跟一个已接受的比较（中间纯连接词）
            # 才并入同一份金额条件，否则是句子别处的比较，不归金额管。
            continue
        value = token if isinstance(token, (int, float)) else _parse_amount_threshold_value(token)
        if value is None:
            return None
        items.append((op, value))
        last_end = end
    return items or None


def _amount_threshold_requirement(
    question: str, card: MetricCard,
) -> list[tuple[str, str, float]] | str | None:
    """原话给退款笔数/金额卡加了单笔金额阈值时，返回 [(列名, 比较符, 阈值), …]。

    只对已证实的退款配对卡（refund_count / refund_amount）生效：它们的
    明细行金额列是 amount，「金额大于 N」就是 `amount > N` 的行级筛选。
    模型漏填阈值时 COUNT 照样语法正确、数字看着正常（返回无阈值的笔数），
    必须由代码补进受限参数；旧入口的模型 SQL 则由护栏核对谓词是否真的兑现。
    区间与并列条件全部生效：每一项都是完整谓词，一项都不能丢。
    返回**字符串**表示原话提到阈值但条件无法确定（数值不明、上下界矛盾），
    调用方必须澄清且执行 0 次；返回 None 表示原话没有阈值诉求。
    """
    if (
        card.metric not in {"refund_count", "refund_amount"}
        or card.source_table.replace("`", "").lower() != "sitindw.dwd_trade_refund_di"
    ):
        return None
    text = (question or "").translate(_FULLWIDTH_TO_HALFWIDTH)
    if not _AMOUNT_COMPARISON_HINT_RE.search(text):
        return None
    items = _amount_threshold_items(text)
    if items is _AMOUNT_OR_MARKER:
        return (
            "原话里的金额条件用了「或」（如「大于 3 或小于 10」），"
            "当前取数只支持同时满足的「且」条件；请改成区间写法"
            "（如「金额在 3 到 10 之间」）或分开查询，本次没有执行取数。"
        )
    if items is None:
        return (
            "原话提到单笔金额阈值（「金额大于…」「金额在…到…之间」），"
            "但阈值数值无法确定（如「几万」「多少」这类不确定写法）。"
            "请给出具体金额后重试，本次没有执行取数。"
        )
    for _op, value in items:
        if not math.isfinite(value):
            return (
                "原话里的单笔金额阈值数值无效，请给出具体金额后重试，"
                "本次没有执行取数。"
            )
    bounds: dict[str, float] = {}
    for op, value in items:
        if op in (">", ">="):
            bounds["lo"] = max(bounds.get("lo", float("-inf")), value)
            bounds["lo_eq"] = op == ">="
        elif op in ("<", "<="):
            bounds["hi"] = min(bounds.get("hi", float("inf")), value)
            bounds["hi_eq"] = op == "<="
    if (
        "lo" in bounds
        and "hi" in bounds
        and (
            bounds["lo"] > bounds["hi"]
            or (
                bounds["lo"] == bounds["hi"]
                and not (bounds.get("lo_eq") and bounds.get("hi_eq"))
            )
        )
    ):
        return (
            "原话里的金额条件互相矛盾（下界大于上界，或边界相等但区间是开的），"
            "没有任何金额能同时满足；请核对金额条件后重试，本次没有执行取数。"
        )
    # 「等于 N」与其它边界一起核对：等于 5 且大于 10 没有任何金额能同时
    # 满足，边界相等时开区间同样矛盾（大于等于10且等于10 满足、大于10且
    # 等于10 不满足）。「不等于」不产生约束，跳过。
    for op, value in items:
        if op != "=":
            continue
        if (
            "lo" in bounds
            and (value < bounds["lo"] or (value == bounds["lo"] and not bounds["lo_eq"]))
        ) or (
            "hi" in bounds
            and (value > bounds["hi"] or (value == bounds["hi"] and not bounds["hi_eq"]))
        ):
            return (
                "原话里的金额条件互相矛盾（等值金额不满足其它边界），"
                "没有任何金额能同时满足；请核对金额条件后重试，本次没有执行取数。"
            )
    result = []
    for op, value in items:
        if isinstance(value, float) and value.is_integer():
            # 整数值保持 int：编译 SQL 与护栏片段都写成 10000，不会一边
            # 10000 一边 10000.0 被 token 级核对误拦。
            value = int(value)
        result.append(("amount", op, value))
    return result


def _refund_pair_replacement(card: MetricCard, kb: MetricCatalog, want_metric: str) -> MetricCard | None:
    """确定性金额/笔数纠错的目标卡——**只认已证实的退款配对**。

    原卡与目标卡都必须是确切 canonical id（refund_count / refund_amount），
    目标卡还要核对 `replacement.metric` 等于目标 id：目录缺卡时 `match_metric`
    可能按别名模糊命中别的卡，不能把纠错落错对象。表名核对保留。
    同表 SUM 并不自动代表货币（`sum(if(status='PAID',1,0))` 是通话订单数），
    非 COUNT 也不意味着金额；其他自定义退款卡沿用既有别名路径。
    """
    if card.source_table.replace("`", "").lower() != "sitindw.dwd_trade_refund_di":
        return None
    try:
        replacement = kb.match_metric(want_metric)
    except KnowledgeBaseError:
        return None
    if (
        replacement.metric != want_metric
        or replacement.source_table.replace("`", "").lower() != "sitindw.dwd_trade_refund_di"
    ):
        return None
    return replacement


def _recheck_metric_by_alias(
    card: MetricCard, question: str, kb: MetricCatalog, note, *, allow_vague: bool = True,
) -> tuple[MetricCard, str]:
    """按**别名契约**复核模型选的指标，必要时纠正（并把纠正写进过程）。

    返回 (卡片, 错误信息)；错误非空时调用方必须澄清且执行 0 次。

    别名清单就是契约——[1] 步把别名喂给模型，就是为了让它把口语归一化到指标名。
    但模型偶尔会选错，而**错的答案是看着正常的**：实测「2026年每个月的总收入」
    同一句跑两次得到两个指标，一次 payment_amount（对）、一次 net_revenue（净营收，
    扣了退款）。后者数字合理、界面无异常，用户分不出答错了。

    判据（只在证据一边倒时才动手）：
      - 问句命中了「已知未录入」短语（付费率、ARPU、GMV、毛利润、投放效果等），
        当前模式又没有同名卡片/别名 → 未录入，澄清且执行 0 次
      - 问句只有「怎么样/还行吗/最赚钱/Top N」而没有指标别名或可继承的指标
        （`allow_vague=False` 表示这是追问，指标可继承）→ 先澄清指标
      - 问句里出现某张卡的 `alias_blockers` 词组、而所选卡没有任何**未被遮住**
        的别名命中 → 该指标未录入，澄清且执行 0 次（「业务利润」≠ daily_profit）
      - 问句里**没有**"净/扣/减"这类减法标记（否则模型选净类是对的）
      - 所选卡是多表派生比率卡、问句带比率标记、竞争命中的是它的分量指标
        → 保留比率卡（「退款金额占支付金额的比例」问的是 refund_rate）
      - 另一张卡片有**更长**的别名命中（`退款记录` 比 `退款` 更具体），
        且模型选的卡片命中的最长别名更短 → 按契约纠正到更具体的那张
      - **明确金额/笔数诉求与所选卡片口径不符时**，只对已证实的退款配对
        （canonical id 恰为 refund_count / refund_amount）做确定性纠正——
        「退款记录一共退了多少钱」首步填成 refund_count 也按金额执行；
        金额名词紧贴「有多少」（「退款金额有多少」）是金额诉求而不是笔数，
        「金额大于10的有多少」里金额是筛选词、仍按笔数；确定不了时澄清且
        执行 0 次。原话同时问条数时笔数诉求优先（金额只是
        筛选/上下文，不改交付金额）。其他表与自定义退款卡不参与确定性纠错
        （同表 SUM 不自动代表货币、非 COUNT 也不意味着金额），保留既有
        别名契约与调用行为
    长度打平或模型选的卡同样具体时不插手：宁可让用户看到模型的原选择，
    也不做半信半疑的改写。
    """
    text = (question or "").strip()
    if not text:
        return card, ""
    # **未录入命中必须在减法早退之前。** 「业务利润减去投放是多少」里「减」会让
    # 函数直接放行模型选的 daily_profit；而真正该说的是「业务利润未录入」。
    blocked_phrases = [phrase for _start, _end, phrase in kb.blocker_hits_in_text(text)]
    if blocked_phrases and not kb.has_unblocked_alias(card, text):
        # 「消息流水」被 payment_amount 的 blocker 遮住，但 pwa_message_revenue
        # 就是拥有这个别名的专用卡：先纠正到专用卡，别把能答的问题拒掉。
        owner = _blocker_owner(kb, text, blocked_phrases)
        if owner is not None and owner.metric != card.metric:
            note(
                "retrieve",
                f"模型选的是「{card.metric}」，但「{'、'.join(dict.fromkeys(blocked_phrases))}」"
                f"属于专用指标「{owner.metric}」，按别名契约纠正",
            )
            return owner, ""
        return card, (
            f"「{'、'.join(dict.fromkeys(blocked_phrases))}」未录入知识库，"
            f"不能按其它指标代答；本次没有执行取数。"
            f"请换成已录入的指标名重新提问，或让口径 owner 补充该指标。"
        )
    # 收入、投放、盈利同句：这是 daily_profit 的复合问法。模型若只选了
    # 净营收或投放花费，按别名契约纠正到复合卡；不然后面的并列守卫会把
    # 它当成两个独立指标拒绝（实测用户原话被拒）。
    profit_composite = _profit_composite_card(text, kb)
    if profit_composite is not None and card.metric != profit_composite.metric:
        note(
            "retrieve",
            f"问句同时提到收入、投放与盈利，模型选的是「{card.metric}」，"
            f"按复合指标纠正为「{profit_composite.metric}」",
        )
        return profit_composite, ""
    period_active = _period_active_card(text, card, kb)
    if period_active is not None and period_active.metric != card.metric:
        note(
            "retrieve",
            f"区间 + 活跃用户数但没要逐日，模型选的是「{card.metric}」，"
            f"按区间去重纠正为「{period_active.metric}」",
        )
        return period_active, ""
    # 已知未录入短语（付费率/ARPU/GMV/毛利/投放效果…）：不能因为模型选了一张
    # 已录入的卡就交付；当前模式里恰好有同名卡片/别名时放行。
    unrecorded = _unrecorded_metric_error(text, kb)
    if unrecorded:
        return card, unrecorded
    # **比率问法不能落到普通金额/计数卡。** 「复购率」不在已知短语表里时，
    # 模型会选一张最近似的已录入卡并执行；问句带「率/比例/占比/除以」而所选卡
    # 不是比率卡、也没有未遮别名证据时，先澄清并给相近指标。
    ratio_match = _RATIO_QUESTION_RE.search(text)
    if ratio_match:
        is_ratio = card.compute.is_ratio
        if is_ratio is None:
            is_ratio = "/" in card.compute.expression
        if not is_ratio and not kb.has_unblocked_alias(card, text):
            suggestions = metric_suggestions(kb.cards, text)
            hint = (
                "相近的已录入指标：" + "、".join(suggestions) + "。"
                if suggestions else "没有找到相近的已录入指标。"
            )
            return card, (
                f"「{ratio_match.group(0)}」是比率类问法，但「{card.metric}」是普通"
                f"金额/计数指标，不能按它代答；本次没有执行取数。{hint}"
                f"如果确实需要这个比率，请让口径 owner 补充指标卡片。"
            )
    # 模糊评价/裸排名问法：没有指标证据时先澄清指标，0 执行。
    if allow_vague:
        vague = _vague_metric_error(text, kb)
        if vague:
            return card, vague
    if any(marker in text for marker in _SUBTRACTION_MARKERS):
        return card, ""
    money_request, count_request = _money_count_signals(text)
    if money_request and not count_request and card.metric == "refund_count":
        # 明确问金额、原卡就是退款笔数卡：同业务同口径的金额卡确定性纠正。
        # 金额只是筛选/上下文、原话明确问多少条时不在这里纠（count_request 分支）。
        replacement = _refund_pair_replacement(card, kb, "refund_amount")
        if replacement is not None:
            note(
                "retrieve",
                f"原话明确问金额，模型选了笔数卡「{card.metric}」，"
                f"按同表金额卡纠正为「{replacement.metric}」",
            )
            logger.info(
                "明确金额诉求纠正笔数卡 was=%s now=%s question=%r",
                card.metric, replacement.metric, text[:60],
            )
            return replacement, ""
        return card, (
            f"原话明确在问「退了多少钱/金额」，解析到的却是笔数口径「{card.metric}」，"
            "也没有能唯一确定的金额卡；请重新说明要查金额还是笔数，"
            "本次没有执行取数。"
        )
    if count_request and card.metric == "refund_amount":
        # 明确问条数/行数、原卡就是退款金额卡：同业务同口径的笔数卡纠正。
        replacement = _refund_pair_replacement(card, kb, "refund_count")
        if replacement is not None:
            note(
                "retrieve",
                f"原话明确问笔数，模型选了金额卡「{card.metric}」，"
                f"按同表笔数卡纠正为「{replacement.metric}」",
            )
            logger.info(
                "明确笔数诉求纠正金额卡 was=%s now=%s question=%r",
                card.metric, replacement.metric, text[:60],
            )
            return replacement, ""
        return card, (
            f"原话明确在问「多少条/行数/笔数」，解析到的却是金额口径「{card.metric}」，"
            "也没有能唯一确定的笔数卡；请重新说明要查金额还是笔数，"
            "本次没有执行取数。"
        )
    hit = kb.match_by_alias_in_text(text)
    if hit is None or hit.metric == card.metric:
        return card, ""
    # **派生比率卡不能被它的分量别名覆盖。** 问句带比率标记（比例/占比/除以…）
    # 而模型选的是一张多表比率卡、竞争命中的又是该卡声明的分量指标时，说明
    # 问的就是这个比率（「退款金额占支付金额的比例」），纠正成分量金额会交付
    # 一个正常-looking 的绝对金额，正文还会自相矛盾地说"算不了比例"。
    if (
        card.is_multi_table
        and _RATIO_QUESTION_RE.search(text)
        and (
            card.compute.is_ratio
            if card.compute.is_ratio is not None
            else "/" in card.compute.expression
        )
        and hit.metric
        in {component.metric_ref for component in card.components if component.metric_ref}
    ):
        return card, ""
    money_request, count_request = _money_count_signals(text)
    if money_request and sql_expression.is_count_expression(
        hit.compute.expression
    ):
        # 纠正目标是笔数卡、原话明确问金额：名词不能覆盖金额诉求。
        return card, ""
    if count_request and sql_expression.is_count_expression(
        card.compute.expression
    ):
        # 模型已选笔数卡、原话明确问条数/行数：来源名词里的「退款」短别名
        # 不能把正确的笔数选择纠正成金额。
        return card, ""
    if _longest_alias_hit(card, text, kb) >= _longest_alias_hit(hit, text, kb):
        return card, ""
    note(
        "retrieve",
        f"模型选的是「{card.metric}」，但问句里命中的别名属于「{hit.metric}」，按别名契约纠正",
    )
    logger.info("按别名契约纠正指标 was=%s now=%s question=%r", card.metric, hit.metric, text[:60])
    return hit, ""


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
        # 失败轮不下发可复跑条件：拒答本身已经是答案，把它的槽位合成 conditions
        # 会制造「一键复跑成另一种结果」的旁路（整段拒答 → 复跑成逐日序列）。
        if result.ok and result.intent and result.card and not result.attribution:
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
    # 多表产品路径本次的分组列（空串 = 按卡片的原关联键）。
    group_dimension: str = ""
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
    # 条件编辑器里已确认的条件：无筛选时默认 plan 由代码给，不再调模型。
    plan_confirmed: bool = False
    previous_plan: QueryPlan | None = None
    # 原话里明确的平台限定（列名, 取值）与排名 N。模型漏掉时要由代码补进
    # 受限参数或核对旧入口的 SQL（见 `_platform_requirement` / `_rank_sql_problem`）。
    required_platform: tuple[str, list[str]] | None = None
    # 原话里明确的单笔金额阈值 [(列名, 比较符, 阈值), …]。区间/并列条件会拆成
    # 多项，对退款笔数/金额卡生效，同样由代码补进受限参数 / 护栏核对旧入口 SQL
    # （见 `_amount_threshold_requirement`）。
    required_amount_filter: list[tuple[str, str, float]] | None = None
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
    # Top N 是排名参数（limit/order by），不是 WHERE 筛选；模型把「top10」
    # 塞进 filters 时不能因为 WHERE 里没有它而反复重试到失败。
    phrases = [phrase for phrase in phrases if not _TOP_N_RE.search(phrase)]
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


#: 自由文本筛选里必须真实存在的字典列 → 业务字典 kind。
#: 非字典列（is_new_user / product_type / order_type 等枚举）不参与这一层。
_FILTER_DICTIONARY_COLUMNS = {"app_name": "app", "channel": "channel"}
#: 平台列除卡片声明值外，还接受数据里真实存在的 unknown。
_PLATFORM_BASE_VALUES = frozenset({"ios", "android", "unknown"})


def _ad_channel_dictionary_applies(card: MetricCard) -> bool:
    """`channel` 在不同表里是两套词表：投放表用广告渠道字典，交易表是支付渠道。

    `dwd_trade_payment_di.channel` 的真实取值是 apple pay / google pay / 网关名，
    拿广告渠道字典（Facebook/Google/TikTok）去校验会把合法的支付渠道查询拦掉。
    只有卡片把这列描述成「广告渠道」时才套业务字典。
    """
    for column in card.entity_columns:
        if column.name.lower() != "channel":
            continue
        text = f"{column.desc} {' '.join(map(str, column.values))}"
        return "广告" in text
    return False


#: 平台列只有声明成这套标准枚举时，才按封闭集合校验取值。
#: `online_duration` 的 IG/SNAPCHAT、`male_consume_coin_7d` 的 pc 都是卡片
#: 明确声明过的真实取值，不能被 ios/android/unknown 的固定枚举误拦。
_STANDARD_PLATFORM_ASCII = frozenset({"ios", "android", "unknown", "platform", "os"})


def _platform_values_closed(card: MetricCard, column_name: str) -> bool:
    """平台列是否只有 ios/android/unknown 这套可穷举的取值。"""
    for column in card.entity_columns:
        if column.name.lower() != column_name.lower():
            continue
        if column.values:
            return True
        text = f"{column.desc} {column.name}".lower()
        return set(re.findall(r"[a-z]+", text)) <= _STANDARD_PLATFORM_ASCII
    return False


def _filter_value_error(sql: str, card: MetricCard, kb: MetricCatalog) -> str:
    """SQL 里的筛选字面量必须能在业务字典/卡片声明里找到，否则澄清且不执行。

    模型自由文本筛选最常见的两种静默错数：`app_name = '女端'`（不是字典里的产品名，
    返回空/0 行）和 `platform = 'web'`（卡片只声明 ios/android/unknown）。
    SQL 语法完全正确、护栏也不会拦，因为这类条件"落实了"，只是永远不命中。
    """
    literals = literal_comparisons(sql)
    problems: list[str] = []
    for column, kind in _FILTER_DICTIONARY_COLUMNS.items():
        if column == "channel" and not _ad_channel_dictionary_applies(card):
            continue
        values = literals.get(column)
        if not values:
            continue
        try:
            _header, entries = load_entities(kind)
        except KnowledgeBaseError:
            continue
        allowed = {normalize_name(str(entry.key)) for entry in entries}
        allowed |= {normalize_name(str(entry.value)) for entry in entries}
        if column == "app_name":
            # 支付/退款卡片把 app_name='unknown' 声明成真实取值（维度映射不到）。
            for entity_column in card.entity_columns:
                if entity_column.name.lower() != "app_name":
                    continue
                if (
                    any(normalize_name(str(value)) == "unknown" for value in entity_column.values)
                    or "unknown" in (entity_column.desc or "").lower()
                ):
                    allowed.add("unknown")
        unknown = [
            value for value in dict.fromkeys(values)
            if normalize_name(value) not in allowed
        ]
        if unknown:
            problems.append(
                f"筛选值「{'、'.join(unknown)}」不在业务字典 {kind} 里（{column}）"
            )
    field = _platform_field(card, kb)
    if field is not None:
        column, declared = field
        # 非标准平台列（IG/SNAPCHAT/pc/iPad/Web…）取值由卡片描述负责，
        # 这里不按固定枚举误杀。
        if _platform_values_closed(card, column):
            allowed = declared | _PLATFORM_BASE_VALUES
            unknown = [
                value for value in dict.fromkeys(literals.get(column.lower(), []))
                if value.strip().lower() not in allowed
            ]
            if unknown:
                problems.append(
                    f"平台筛选值「{'、'.join(unknown)}」不在指标声明的取值里"
                    f"（{column} 只支持 {'、'.join(sorted(allowed))}）"
                )
    if not problems:
        return ""
    return (
        f"{'；'.join(problems)}。这可能是名称写错，也可能是库里的真实取值还不存在；"
        f"本次没有执行取数。请确认名称后重试，或让口径 owner 补充业务字典/枚举声明。"
    )


#: 出现这些词说明用户问的是「支付来源/内购」，`pay_source` 才是对的列。
_PLATFORM_SOURCE_HINTS = ("内购", "支付来源", "支付通道", "pay_source", "网关", "应用内", "unified")


def _platform_column_error(question: str, sql: str, card: MetricCard) -> str:
    """平台词必须落在 `platform` 列，不能写成 `pay_source`。

    `platform`（用户所属平台）与 `pay_source`（这笔支付走的是 iOS 内购还是
    三方网关）是两个不同口径：真实数据里同一天 `platform <> 'ios'` 与
    `pay_source <> 'ios'` 相差 20% 以上。模型经常把「不要 iOS」写成
    `pay_source <> 'ios'`，SQL 正常、数字看着正常，但回答的是另一个问题。
    """
    text = question or ""
    tokens = list(dict.fromkeys(
        match.group(0).lower() for match in _PLATFORM_TOKEN.finditer(text)
    ))
    if not tokens or any(hint.lower() in text.lower() for hint in _PLATFORM_SOURCE_HINTS):
        return ""
    literals = literal_comparisons(sql)
    bad = [
        value for value in dict.fromkeys(literals.get("pay_source", []))
        if value.strip().lower() in {"ios", "android"}
    ]
    if bad:
        return (
            f"「{'、'.join(bad)}」是平台词，但 SQL 把它写在了 pay_source（支付来源）上；"
            f"平台条件必须用 platform 列。请重写 SQL：平台用 platform，"
            f"只有明确问内购/支付来源时才用 pay_source。"
        )
    negated = [
        token for token in tokens
        if parse._platform_negated(text, _PLATFORM_VALUE.get(token, token))
    ]
    if negated and not literals.get("platform"):
        return (
            f"原话在排除平台「{'、'.join(negated)}」，但 SQL 里没有 platform 条件；"
            f"请按 platform <> '…' 或 platform NOT IN (…) 重写，不能把排除静默丢掉。"
        )
    return ""


_MEMBERSHIP_REVENUE_RE = re.compile(
    r"会员(?:收入|费|订阅|营收)|订阅(?:收入|金额|营收)"
)
_SUBSCRIPTION_FILTER_RE = re.compile(
    r"product_type\s*(?:=|in)\s*\(?\s*'subscription'", re.IGNORECASE,
)


def _membership_filter_error(question: str, sql: str, card: MetricCard) -> str:
    """「会员收入/订阅收入」必须带 product_type='subscription'。

    模型约 4/10 次只给全量支付金额，正文却写「本次会员收入按…」；真实数据里
    全量与订阅口径相差 8 倍以上。漏了订阅过滤就不能交付。
    """
    if card.metric not in ("payment_amount", "net_revenue"):
        return ""
    if not _MEMBERSHIP_REVENUE_RE.search(question or ""):
        return ""
    if _SUBSCRIPTION_FILTER_RE.search(sql or ""):
        return ""
    return (
        "「会员收入/订阅收入」要按订阅口径统计，SQL 里缺少 "
        "product_type = 'subscription'；本次没有执行取数。"
        "请改写成订阅口径，或明确说明要查全量支付金额。"
    )


_ROW_LEVEL_HINT = re.compile(r"单笔|每笔|逐笔|明细|每一条|每条")
_AGGREGATE_AMOUNT_HINT = re.compile(
    r"(金额|收入|营收|退款|花费|成本|利润|付费)[^。；;！!？?\n]{0,12}"
    r"(大于|超过|高于|小于|低于|不少于|不超过|>=|<=|>|<)"
)
_ROW_AMOUNT_FILTER = re.compile(r"\bwhere\b[\s\S]{0,500}?\bamount\b\s*(?:>|<|>=|<=|=)\s*\d", re.I)


def _aggregate_threshold_row_filter(question: str, sql: str, card: MetricCard) -> str:
    """聚合金额条件被写成行级 WHERE 时拦下（旧模型 SQL 路径）。

    「支付金额大于 1 的金额合计」在网页编译器里是 `HAVING sum(amount) > 1`；
    CLI/飞书/旧 `/api/ask` 的模型 SQL 可能写成 `WHERE amount > 1`，于是只统计
    单笔大于 1 的交易，2599.05 而不是全量 2617.86。只对 `sum(amount)` 单表卡、
    且原话没有「单笔/每笔/明细」时生效；让模型按 HAVING 重写，重试仍失败就
    如实放弃，不交付行级过滤后的数。
    """
    if card.is_multi_table:
        return ""
    # 退款配对卡的「金额大于 N」是**单笔明细**筛选，由
    # `_amount_threshold_requirement` 专门处理，不属于聚合 HAVING。
    if card.metric in {"refund_count", "refund_amount"}:
        return ""
    if not re.search(r"\bsum\s*\(\s*amount\s*\)", card.compute.expression, re.I):
        return ""
    if _ROW_LEVEL_HINT.search(question or ""):
        return ""
    if not _AGGREGATE_AMOUNT_HINT.search(question or ""):
        return ""
    if not _ROW_AMOUNT_FILTER.search(sql or ""):
        return ""
    return (
        "原话是聚合金额条件（如「支付金额大于 1」），SQL 却把阈值写成了行级 "
        "`WHERE amount > 1`，只统计单笔大于阈值的交易。请把条件改写成 "
        "`HAVING sum(amount) > 1`；如果用户确实说的是「单笔/每笔」金额，"
        "再保留行级筛选并说明。"
    )


def _entity_requirement_fragments(spec: _QuerySpec) -> list[str]:
    """实体过滤在护栏里的期望片段；计算维度要按表达式写，不能按物理列写。"""
    expressions = {
        column.name: column.expression
        for column in spec.card.entity_columns if column.expression
    }
    rendered = {
        (f"({expressions[column]})" if column in expressions else column): value
        for column, value in spec.entity_filters.items()
    }
    return entity_filter_fragments(rendered)


def _generate_guard_execute(spec: _QuerySpec) -> _Outcome:
    """跑一遍 [5][6][7]。**不重试**——重试循环留在调用方（`_run_impl` / 归因各自决定）。"""
    card = spec.card
    note = spec.note
    structured = spec.kb.mode != "knowledge" or getattr(spec, "structured", False)
    assembled: multitable.AssembledSql | None = None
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
        try:
            assembled = multitable.build_multi(
                card,
                spec.partition_clause,
                spec.kb,
                time_grain=grain,
                group_dimension=spec.group_dimension,
                side_filters=entity_filter_fragments(spec.entity_filters),
            )
        except ValueError as error:
            return _Outcome(fatal=str(error))
        sql = assembled.sql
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
                required_amount_filter=spec.required_amount_filter,
                required_rank=spec.required_rank,
                required_rank_descending=spec.required_rank_descending,
                clear_rank=spec.clear_rank,
                plan_confirmed=spec.plan_confirmed,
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
    # 小时表的分区边界必须是 10 位、且覆盖 00 与 23 时。模型若写成 8 位日边界
    # （pt='20261211'）或只覆盖半天，SQL 能跑但结果会静默偏小/为空。
    if card.partition.is_hourly and spec.partition_clause:
        expected_hours = set(re.findall(r"'(\d{10})'", spec.partition_clause))
        present_hours = set(
            re.findall(
                rf"{re.escape(spec.partition_key)}\s*(?:=|>=|<=|>|<)\s*['\"]?(\d{{10}})",
                sql,
                re.I,
            )
        )
        if expected_hours - present_hours:
            return _Outcome(
                sql=sql,
                error_feedback=(
                    "小时表的分区必须用 10 位 yyyyMMddHH 边界，并覆盖算出来的 "
                    f"{'、'.join(sorted(expected_hours))}；"
                    "例如 pt >= '2026121100' AND pt <= '2026121123'。"
                    "写成 8 位日分区或只覆盖半天会让 DAU/MAU 静默偏小。"
                ),
            )
    # **时间粒度义务放在真正聚合的那层。** 产品路径把 GROUP BY 下推到各分量子查询，
    # 最终组装语句外层没有 GROUP BY；只按最外层核会把一条正确的 SQL 误拦。
    # 所以先逐分量按「单表严格档」核对分区、该侧过滤、粒度表达式和**完整分组键**，
    # 再核对最终组装语句的表、投影、范围与 JOIN 形状（后者仍走拼装档）。
    for layer in (assembled.layers if assembled is not None else ()):
        layer_check = check_sql(
            layer.sql,
            spec.allowed,
            partition_key=spec.partition_key,
            required_filters=[
                *layer.filters,
                *entity_filter_fragments(spec.entity_filters),
            ],
            partition_range=(spec.p_start, spec.p_end),
            required_expressions=list(layer.time_expressions),
            required_group_by=list(layer.group_by),
            provenance="model",
        )
        if not layer_check.ok:
            return _Outcome(
                sql=sql,
                fatal=(
                    f"按卡片拼出来的分量 SQL 没过护栏（分量 {layer.key}），"
                    f"这多半是卡片写错了：\n{layer_check.reason}\n\n分量 SQL：\n{layer.sql}"
                ),
            )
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
            *_entity_requirement_fragments(spec),
            # 「只看 iOS」是用户明确条件，不是卡片口径：模型/编译结果都必须真的
            # 落到 WHERE 里，不能静默改回全平台。
            *(
                entity_filter_fragments(
                    {spec.required_platform[0]: spec.required_platform[1]}
                )
                if spec.required_platform else []
            ),
            # 「金额大于 N」「金额在 3 到 10 之间」的阈值同理：旧入口的模型 SQL
            # 漏写任何一个谓词都会静默换口径，护栏必须核对每一条谓词真的兑现。
            *(
                [
                    (
                        f"{column} {op} {_decimal_threshold_text(value)}"
                    )
                    for column, op, value in spec.required_amount_filter
                ]
                if spec.required_amount_filter else []
            ),
        ],
        # 度量表达式也必须对上：`sum(amount)` 被写成 `sum(amount)*100`、`sum(distinct amount)`、
        # `count(amount)`、换个字段，别名却还叫 payment_amount——**这是此前完全没有的一层**，
        # 而它产出的正是"跑通了、数看着正常、口径是编的"那类错数。
        # 多表卡片的投影是代码按分量重写的（`t1.refund / t1.payment AS ratio`），与
        # `compute.expression` 不同形，对它核会误拦，所以跳过。
        required_measure="" if card.is_multi_table else card.compute.expression,
        # 时间粒度也必须真的落进 SQL：模型漏写、或自己换成 date_format，
        # 分出来的粒度就不是用户要的，而 SQL 照样跑得通、数字看着正常。
        # 产品路径的粒度义务已在上面的分量层核过，这里不再要求最外层有它；
        # 显式按天是代码投影（外层无 GROUP BY，日期列改名 stat_date），
        # 分组义务同样不适用，结果层的分组列核对（_missing_group_columns）兜底。
        required_expressions=(
            []
            if assembled is not None and (assembled.layers or assembled.projected_day)
            else spec.time_expressions
        ),
        # 代码算好的区间，用来核对 SQL 没把范围写飞（写 20200101 会扫两年）
        partition_range=(spec.p_start, spec.p_end),
        # 最终 JOIN 的 ON 键集合与方向必须和卡片关联规则一致：
        # 少一个关联键，两侧按更粗的键对齐，同一用户被重复计数而界面正常。
        required_join_on=assembled.join_on if assembled is not None else None,
        required_join_type=assembled.join_type if assembled is not None else None,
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

    # 旧模型 SQL 路径：聚合金额条件不能写成行级 WHERE。
    if not structured:
        aggregate_error = _aggregate_threshold_row_filter(spec.question, sql, card)
        if aggregate_error:
            note("guard", "聚合金额条件被写成了行级过滤")
            return _Outcome(sql=sql, error_feedback=aggregate_error)

    # **平台词必须落在 platform 列。** 写成 pay_source 时数字差 20%+，而 SQL
    # 语法完全正常；自然语言路径允许重写一次，编译/拼装路径直接澄清。
    platform_error = _platform_column_error(spec.question, sql, card)
    if platform_error:
        note("guard", "平台条件没有落在 platform 列")
        if structured or card.is_multi_table:
            return _Outcome(sql=sql, fatal=platform_error)
        return _Outcome(sql=sql, error_feedback=platform_error)

    membership_error = _membership_filter_error(spec.question, sql, card)
    if membership_error:
        note("guard", "会员/订阅收入缺少 product_type 过滤")
        if structured or card.is_multi_table:
            return _Outcome(sql=sql, fatal=membership_error)
        return _Outcome(sql=sql, error_feedback=membership_error)

    # **筛选值必须真实存在。** 语法正确、条件也"落实"了，但值不在字典/枚举里时
    # SQL 会静默返回空/0，用户看到的是"没有数据"或一个 0。执行前拦下并澄清。
    invalid_filter = _filter_value_error(sql, card, spec.kb)
    if invalid_filter:
        note("guard", "筛选值不在业务字典/枚举里")
        return _Outcome(sql=sql, fatal=invalid_filter)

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


def _wants_whole_period(question: str) -> bool:
    """原话是不是明确要“整段合成一个数”。

    逐日去重类卡片在跨天时只能给日序列；把日值加起来得到的不是整段真值。
    模型有时会把“这段时间整体退款用户率”抹成默认日序列——那样用户会看到
    一串日值，却以为自己拿到了区间汇总。所以先按原话识别整段诉求，再拒绝。
    """
    return bool(
        re.search(
            r"整体|合计|合起来|合并成|总(共|计|和)|一个数|单个值|整段|整段区间|全区间",
            question or "",
            re.IGNORECASE,
        )
    )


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
    time_expr, grain_alias = time_grain_sql(
        grain, partition_key, hourly=card.partition.is_hourly
    )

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
            if error_feedback and "样例数据里没有" in error_feedback:
                # fixture 缺表：重试只会拿到同一句错误，直接交付明确原因。
                break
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
        # 本地 fixture 缺表不是 SQL 写错，重试三次也只会得到同一句「样例数据里没有」。
        if error_feedback and "样例数据里没有" in error_feedback:
            message = (
                "本地样例数据缺少这张表，无法完成查询；这不是 SQL 写错，"
                f"换真实数据源或补 fixture 后再试。\n\n最后一次的错误：{error_feedback}"
            )
        else:
            message = (
                f"重试 {settings.max_sql_retry} 次仍未成功，交给人工看一下。\n\n"
                f"最后一版 SQL：\n{sql}\n\n最后一次的错误：{error_feedback}"
            )
        return PipelineResult(
            ok=False,
            question=question,
            message=message,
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


def _grain_label(day: date, grain: str) -> str:
    """把一天映射成 SQL 时间粒度别名里的标签（与 time_grain_sql 同格式）。"""
    if grain == "day":
        return day.strftime("%Y%m%d")
    if grain == "week":
        iso = day.isocalendar()
        return f"{iso.year}-W{iso.week}"
    if grain == "month":
        return day.strftime("%Y%m")
    if grain == "quarter":
        return f"{day.year}-Q{(day.month - 1) // 3 + 1}"
    if grain == "year":
        return str(day.year)
    raise ValueError(f"不认识的时间粒度：{grain}")


def _label_key(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _zero_fill_single_table(
    result: QueryResult,
    card: MetricCard,
    *,
    grain: str,
    partition_key: str,
    start: str,
    end: str,
) -> str:
    """单表 missing: zero 的缺行补 0；返回给用户看的说明（空串表示没补）。

    只处理无业务分组的结果：单值或单一时间粒度。按产品/渠道分组时缺分区
    意味着整组未知，不能凭空造出所有产品，调用方不会走到这里。
    """
    if (
        card.is_multi_table
        or card.missing != "zero"
        or card.metric not in result.columns
        or result.truncated
    ):
        return ""
    metric_index = result.columns.index(card.metric)
    if not grain:
        if result.row_count == 0:
            result.columns = [card.metric]
            result.rows = [[0]]
            result.row_count = 1
            return "查询区间内没有命中行，按 0 计"
        if result.row_count == 1 and result.rows[0][metric_index] is None:
            result.rows[0][metric_index] = 0
            return "没有命中行，按 0 计"
        return ""

    alias = time_grain_sql(
        grain, partition_key, hourly=card.partition.is_hourly
    )[1]
    if alias not in result.columns:
        return ""
    label_index = result.columns.index(alias)
    start_day = date(int(start[:4]), int(start[4:6]), int(start[6:]))
    end_day = date(int(end[:4]), int(end[4:6]), int(end[6:]))
    expected: list[str] = []
    seen: set[str] = set()
    cursor = start_day
    while cursor <= end_day:
        label = _grain_label(cursor, grain)
        if label not in seen:
            seen.add(label)
            expected.append(label)
        cursor += timedelta(days=1)
    existing = {_label_key(row[label_index]): row for row in result.rows}
    missing = [label for label in expected if label not in existing]
    if not missing:
        return ""
    width = len(result.columns)
    for label in missing:
        row = [None] * width
        row[label_index] = label
        row[metric_index] = 0
        existing[label] = row
    outside = [row for key, row in existing.items() if key not in seen]
    result.rows = [existing[label] for label in expected if label in existing] + outside
    result.row_count = len(result.rows)
    shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
    return f"{alias} 缺 {shown}（共 {len(missing)} 个）按 0 补齐"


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

        if conditions is None and pre_intent is None:
            # 直接入口（飞书 legacy 等）没有首步理解那道「原话时间复核」：
            # 模型把「近7天」填成「昨天」时会按过期槽位静默执行单日，区间合计
            # 只剩一天。这里与 `parse._validate_entry_time` 的 explicit 分支对齐——
            # 原话时间优先，确定不了口径就 0 执行澄清，绝不静默换窗口。
            intent = parse.reconcile_direct_time(question, intent, kb, today=today)


        # **纯寒暄/收尾句不能落进指标聚合。** 「谢谢你，先这样」整句没有任何
        # 取数依据，模型误判成指标查询时会给一个错误但可执行的指标槽位——执行
        # 一条无关的 SUM 是最坏的那种"看着正常"的错误。与首步理解的强制分流
        # 共用同一判据，已确认条件复跑（conditions 非空）不经过这里。
        if conditions is None and parse._PLEASANTRY.fullmatch((question or "").strip()):
            note("parse", "识别到寒暄/收尾，本轮不执行取数")
            return _result(
                ok=False,
                question=question,
                message=(
                    "这句话看起来是寒暄或收尾，不像是要查数。"
                    "需要查数的话可以说「近7天各产品的支付金额」这样的问法，"
                    "也可以问某个指标的口径。"
                ),
                intent=intent,
                steps=steps,
                final_answer=True,
                conversation_id=conversation.id if conversation else "",
            )

        # **明细/导出类问法不能落进指标聚合。** 用户要的是「按表看原始行」
        # （导出全部订单信息 / 全部字段 / 原始记录），而模型可能把它映射成某个
        # 单表指标，执行一个函数正确、口径完全无关的 SUM。这种情况必须在执行前
        # 确定性拒答；结果页的 CSV 导出只导出本次查询的聚合结果，不是按表导明细。
        if conditions is None and _EXTERNAL_SHEET_RE.search(question or ""):
            note("parse", "识别到飞书表格/文档链接，本轮不读取外部内容")
            return _result(
                ok=False,
                question=question,
                intent=intent,
                steps=steps,
                final_answer=True,
                message=(
                    "我读不了飞书表格/文档链接里的内容，也不能按外部表格逐用户查询。"
                    "请把要查的指标、时间范围和筛选条件直接写出来（例如「昨天支付金额」），"
                    "或把表格里的关键条件整理成文字。"
                ),
                conversation_id=conversation.id if conversation else "",
            )
        if conditions is None and _raw_detail_request(question):
            note("parse", "识别到明细/导出类问法，本轮不执行指标聚合")
            return _result(
                ok=False,
                question=question,
                message=(
                    "这句话要的是按表导出的明细数据（如全部订单信息、全部字段、"
                    "原始记录），不是在查某个指标。本项目只能按指标卡片做聚合查询，"
                    "结果页可以导出本次查询的 CSV；不能按任意表导出明细行。"
                    "请改成指标问法（例如「昨天支付金额是多少」），"
                    "或到数据平台用 SQL 导出。"
                ),
                intent=intent,
                steps=steps,
                final_answer=True,
                conversation_id=conversation.id if conversation else "",
            )

        # **多个独立指标不能在一条查询里悄悄只答一个。** 原话用「和/与/、」并列
        # 点名了两张卡片（「支付金额和退款金额分别是多少」）时，模型往往只给一个
        # metric（甚至一个都不给）；执行链路一次只交付一个指标，必须说清并列出
        # 识别到的指标，执行 0 次 SQL（见 `_parallel_terms` 的最长别名匹配）。
        # 未录入的指标短语（「业务利润和收入」里的业务利润）同样要保留在澄清里，
        # 不能删掉后静默只答收入。
        if conditions is None and _profit_composite_card(question, kb) is None:
            parallel_terms = _parallel_terms(question, kb)
            if parallel_terms:
                labels = "、".join(
                    (
                        f"「{term.card.aliases[0] if term.card.aliases else term.card.metric}」"
                        f"（{term.card.metric}）"
                        if term.card is not None
                        else f"「{term.phrase}」（未录入）"
                    )
                    for term in parallel_terms
                )
                note("parse", "识别到多个独立指标，本轮不执行取数")
                return _result(
                    ok=False,
                    question=question,
                    message=(
                        f"这句话同时要查 {len(parallel_terms)} 个指标：{labels}。"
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
            card, alias_error = _recheck_metric_by_alias(
                # 归因切片会把「按用户等级拆」这类只有维度的短句当成工具调用；
                # 这类句子交给维度校验，不能按「没说指标」拒掉。
                card, question, kb, note,
                allow_vague=not is_followup and not intent.attribution,
            )
            if alias_error:
                return _result(
                    ok=False,
                    question=question,
                    card=card,
                    intent=intent,
                    steps=steps,
                    final_answer=True,
                    message=alias_error,
                    conversation_id=conversation.id if conversation else "",
                )
        # **纠正要写回意图**：下一轮追问继承的是 `Turn.intent`，而 `Turn.metric`
        # 用的是 `card.metric`——只改卡片不改意图的话，两者会不一致，用户接着问
        # 「分析下什么原因」时继承到的是**没纠正的那个指标**。
        # 实测症状：第一轮把「总收入」选成 net_revenue 又被纠正成 payment_amount，
        # 第二轮继承了 net_revenue——而它是多表卡片、没有可拆维度，归因直接被拒，
        # 用户看到的是一句"这次没做归因"。
        if card.metric and card.metric != intent.metric:
            intent.metric = card.metric
        # 退款卡本身只统计退款；原话里的「类型为 REFUND」是冗余限定。
        # 模型会把它当成无法表达的筛选而整轮失败（实测 q082）。
        if card.metric in ("refund_amount", "refund_count"):
            redundant = [
                phrase for phrase in intent.filters
                if re.search(
                    r"(?:类型|transaction_type)\s*(?:为|是|=)?\s*['\"]?refund\b"
                    r"|\brefund\b\s*(?:类型|transaction_type)",
                    phrase, re.I,
                ) and not re.search(r"chargeback|alert|\bpay\b|支付", phrase, re.I)
            ]
            if redundant:
                intent.filters = [
                    phrase for phrase in intent.filters if phrase not in redundant
                ]

        # 「女端/男端」这类限定词模型很容易直接丢掉，SQL 会变成全平台合计。
        segment_error = _segment_qualifier_error(question, card)
        if segment_error:
            return _result(
                ok=False,
                question=question,
                card=card,
                intent=intent,
                steps=steps,
                final_answer=True,
                message=segment_error,
                conversation_id=conversation.id if conversation else "",
            )

        raw_provider_error = _raw_provider_error(question, card)
        if raw_provider_error:
            return _result(
                ok=False,
                question=question,
                card=card,
                intent=intent,
                steps=steps,
                final_answer=True,
                message=raw_provider_error,
                conversation_id=conversation.id if conversation else "",
            )
        table_error = _foreign_table_error(question, card)
        if table_error:
            return _result(
                ok=False,
                question=question,
                card=card,
                intent=intent,
                steps=steps,
                final_answer=True,
                message=table_error,
                conversation_id=conversation.id if conversation else "",
            )

        # ---- [2.5] 原话里**明确的**平台限定 / 排名 ----
        # 模型漏掉这些条件时，编译出来的 SQL 照样语法正确、数字看着正常，只是覆盖面
        # 完全不同（全平台 / 全量）。这里在执行之前用原话与卡片声明核对：
        #   - 平台：能确定就补进筛选和受限参数；无法确定就提示，不补任何未确认条件。
        #   - 排名：确定 N 后强制 limit/排序；旧入口则核对生成的 SQL 真的兑现了。
        # 已确认的 conditions 是用户选定的存量参数，跳过这一段。
        required_platform: tuple[str, list[str]] | None = None
        required_amount_filter: list[tuple[str, str, float]] | None = None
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
            amount_threshold = _amount_threshold_requirement(question, card)
            if isinstance(amount_threshold, str):
                return _result(
                    ok=False, question=question, card=card, intent=intent, steps=steps,
                    final_answer=True, message=amount_threshold,
                    conversation_id=conversation.id if conversation else "",
                )
            if amount_threshold is not None:
                required_amount_filter = amount_threshold
                for _column, op, value in amount_threshold:
                    phrase = f"金额{op}{_decimal_threshold_text(value)}"
                    if phrase not in intent.filters:
                        intent.filters.append(phrase)
                note(
                    "parse",
                    "原话明确限定单笔金额："
                    + " 且 ".join(
                        f"{column} {op} {_decimal_threshold_text(value)}"
                        for column, op, value in amount_threshold
                    )
                    + "（已写入查询条件）",
                )
            product_values, product_error = _explicit_product_requirement(
                question, card, kb, intent
            )
            if product_error:
                return _result(
                    ok=False, question=question, card=card, intent=intent, steps=steps,
                    final_answer=True, message=product_error,
                )
            if product_values is not None:
                if product_values:
                    note(
                        "parse",
                        f"原话明确点名产品：{'、'.join(product_values)}（已补进实体条件）",
                    )
                else:
                    note("parse", "原话明确要求全部产品（取消产品筛选），已去掉产品限定")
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
            or intent.plan.unsupported
        ):
            # 产品限定（`app_name =` / `in`）是可折叠的受限参数：编辑器把产品选择
            # 放在 entity 里，而 QueryPlan 里也可能带同一条。先归一成规范产品集合，
            # 存回 entity，再从 plan 里摘掉；其余参数（HAVING、排序、Top N、
            # 其他列、unsupported）一律明确拒绝，不静默忽略。
            # 折叠前先核对原始 conditions：`to_intent()` 在 plan 有 filters 时用计划
            # 短语整体替换 conditions.filters，折叠会把这些短语摘掉——原文筛选若
            # 不是 plan 渲染出来的短语，就会在折叠后被静默吞掉（执行一个没带该
            # 筛选的查询）。任何未消费项都按多表筛选的同一规则拒绝。
            if conditions is not None and conditions.filters:
                rendered = {
                    phrase
                    for item in intent.plan.filters
                    for phrase in _plan_filter_phrases(item, _product_filter_label(card))
                }
                leftover = [
                    phrase for phrase in conditions.filters if phrase.strip() not in rendered
                ]
                if leftover:
                    return _result(
                        ok=False, question=question, card=card, intent=intent, steps=steps,
                        message="本次包含额外筛选：" + "、".join(leftover)
                        + "。多表指标和归因暂不支持这些筛选，请去掉筛选或查询对应的单表指标。",
                    )
            plan_problem = _fold_product_plan(intent, card, kb)
            if plan_problem:
                return _result(
                    ok=False, question=question, card=card, intent=intent, steps=steps,
                    message=plan_problem,
                )
        if intent.filters and (card.is_multi_table or intent.attribution or attribution_mode):
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                message="本次包含额外筛选：" + "、".join(intent.filters)
                + "。多表指标和归因暂不支持这些筛选，请去掉筛选或查询对应的单表指标。",
            )
        ctx_group_dimension = ""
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
            support = multitable.product_capability(card, kb)
            # 时间粒度与业务维度分开：时间粒度作用在分区列上，业务维度必须双侧
            # 核对通过才能用。只开放产品（app_name），其他维度（渠道、平台…）
            # 仍明确拒绝——静默忽略会让「各渠道的退款率」拿到一个总量，
            # 解读还会把它说成"只有一个渠道"，用户分不出这不是他问的拆解。
            business_dimensions: list[str] = []
            grains: list[str] = []
            for dimension in intent.dimensions:
                grain = retrieve.normalize_time_grain(dimension)
                if grain:
                    if grain not in grains:
                        grains.append(grain)
                elif dimension.strip():
                    business_dimensions.append(dimension)
            if len(grains) > 1:
                return _result(
                    ok=False,
                    question=question,
                    message=(
                        f"这一句同时要求了多个不同的时间粒度（{'、'.join(grains)}），"
                        f"无法合成为同一张结果；请每次只保留一个粒度再查。"
                    ),
                    card=card,
                    intent=intent,
                    steps=steps,
                )
            group_dimension = ""
            if business_dimensions:
                # 新用户口径在两侧定义不同（支付表按支付日、退款表按退款日），
                # 按新用户拆组合指标要先确认人群归属——静默执行会给出一个
                # 看着正常、口径却是编的数。
                if any(
                    word.strip() in {"新用户", "新老用户", "老用户", "新客", "老客"}
                    or retrieve._normalize_dimension(word, card) == "is_new_user"
                    for word in business_dimensions
                ):
                    return _result(
                        ok=False,
                        question=question,
                        card=card,
                        intent=intent,
                        steps=steps,
                        message=(
                            "「新用户」在这张指标的两张表里口径不同：支付表按支付日、"
                            "退款表按退款日定义。按新用户拆退款率需要先确认人群归属"
                            "（按支付日还是退款日判新老），本次没有执行取数；"
                            "确认后请分别查询两张单表指标。"
                        ),
                    )
                if not support.group_enabled:
                    return _result(
                        ok=False,
                        question=question,
                        message=(
                            f"「{card.qualified}」是多表指标，SQL 按卡片声明的关联键拼装，"
                            f"不支持按「{'、'.join(business_dimensions)}」拆解。"
                            + (
                                f"产品拆分当前不可用：{support.group_reason}。"
                                if support.declared else
                                "可以按天 / 周 / 月等时间粒度看，或换一张支持该维度的单表指标。"
                            )
                        ),
                        card=card,
                        intent=intent,
                        steps=steps,
                    )
                try:
                    columns = retrieve.resolve_dimensions(
                        card, business_dimensions, kb
                    ).columns
                except KnowledgeBaseError as error:
                    return _result(
                        ok=False, question=question, message=str(error), card=card,
                        intent=intent, steps=steps,
                    )
                if columns != [multitable.PRODUCT_DIMENSION]:
                    return _result(
                        ok=False,
                        question=question,
                        message=(
                            f"「{card.qualified}」本轮只开放按产品（{multitable.PRODUCT_DIMENSION}）"
                            f"拆解，收到的是「{'、'.join(business_dimensions)}」。"
                        ),
                        card=card,
                        intent=intent,
                        steps=steps,
                    )
                group_dimension = multitable.PRODUCT_DIMENSION
                # 产品路径的行键由本次目标键决定（时间粒度别名 + 产品）；
                # 不再要求裸 pt，否则无时间分组的产品行会被判“缺分组列”。
                dimensions = [group_dimension]
            # 用户要按月/按年时：求和类卡片可以在代码拼出来的 SQL 外面再汇总一层
            # （月度比率 = sum(分子)/sum(分母)，这才是对的）；去重计数类不行——
            # 把"每天的去重人数"加总毫无意义，那种情况明确说不支持。
            for grain in grains:
                reason = multitable.unsupported_grain_reason(card, grain)
                if reason:
                    return _result(
                        ok=False,
                        question=question,
                        message=reason,
                        card=card,
                        intent=intent,
                        steps=steps,
                    )
                if group_dimension and grain not in multitable.PRODUCT_TIME_GRAINS:
                    return _result(
                        ok=False,
                        question=question,
                        message=(
                            f"「{card.qualified}」按产品拆分时只支持日 / 周 / 月粒度，"
                            f"本轮的「{GRAIN_LABELS.get(grain, grain)}」组合超出了已批准范围。"
                            f"请只保留产品分组，或改成日 / 周 / 月再看。"
                        ),
                        card=card,
                        intent=intent,
                        steps=steps,
                    )
            ctx = retrieve.build_multi_context(
                card, kb, time_grains=grains, dimensions=dimensions
            )
            # 供 SQL 拼装：产品分组键存在 ctx 里，别改共享卡对象的 join.keys。
            ctx_group_dimension = group_dimension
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
        entity_filters = _pay_source_entity_filters(intent.entity, card, question)
        if entity_filters is None:
            entity_filters = _payment_channel_entity_filters(intent.entity, card, kb)
        if entity_filters is None:
            entity_filters = resolve_entity(intent.entity, kb)
        # unified 是 pay_source 独有的值；首步有时把 ios/android/unified 填成
        # app_name 或 platform，甚至什么都不填。这里按原话做确定性兜底，
        # 避免同一句话因为模型波动在 汇总/错维度 之间跳。
        if (
            not card.is_multi_table
            and re.search(r"\bunified\b", question or "", re.I)
            and "pay_source" in {str(column.name).lower() for column in card.entity_columns}
        ):
            tokens = [
                {"andriod": "android", "andro": "android", "安卓": "android", "苹果": "ios"}.get(
                    token.lower(), token.lower()
                )
                for token in re.findall(r"ios|android|andriod|unified|安卓|苹果", question or "", re.I)
            ]
            tokens = list(dict.fromkeys(tokens))
            if tokens:
                entity_filters = {
                    key: value for key, value in (entity_filters or {}).items()
                    if str(key).lower() not in ("app_name", "platform")
                }
                entity_filters["pay_source"] = tokens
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
        # pay_source 已折叠成实体过滤：原话短语不能再留在 intent.filters 里，
        # 否则编译层会认为"还有额外筛选没解析"而拒绝（实测 q065）。
        if any(str(key).lower() == "pay_source" for key in entity_filters):
            pay_source_phrases = [
                phrase for phrase in intent.filters
                if re.search(r"pay[_ ]?source|支付来源|支付通道", phrase, re.I)
            ]
            if pay_source_phrases:
                intent.filters = [
                    phrase for phrase in intent.filters if phrase not in pay_source_phrases
                ]
            pay_values = next(
                (
                    value for key, value in entity_filters.items()
                    if str(key).lower() == "pay_source"
                ),
                None,
            )
            # ios/android/unified 是支付来源，不是产品也不是平台：模型常把它们
            # 填成 app/平台维度，GROUP BY app_name/platform 会得到错误的拆分。
            # 先摘掉这两个错误维度，再按用户是否要"分别看"决定是否按 pay_source 分组。
            if not card.is_multi_table:
                keep_product = bool(re.search(
                    r"各产品|按产品|分产品|每个产品|各\s*app|按\s*app|各应用", question or "", re.I,
                ))
                keep_platform = bool(re.search(
                    r"各平台|按平台|分平台|每个平台", question or "", re.I,
                ))
                dimensions = [
                    item for item in dimensions
                    if not (
                        (str(item).lower() == "app_name" and not keep_product)
                        or (str(item).lower() == "platform" and not keep_platform)
                    )
                ]
                if (
                    isinstance(pay_values, list) and len(pay_values) > 1
                    and _MULTI_VALUE_BREAKDOWN_RE.search(question or "")
                ):
                    dimensions = [*dimensions, "pay_source"]
                ctx = retrieve.build_context(
                    card, dimensions, kb, time_grains=ctx.time_grains,
                )
        # 原话点名了多个产品、又没要"合计"时，默认按产品拆开；直接求和会
        # 把「gcv2 和 waffle 的支付金额」答成一个总数。
        app_values = next(
            (value for key, value in entity_filters.items() if str(key).lower() == "app_name"),
            None,
        )
        if (
            not card.is_multi_table
            and isinstance(app_values, list) and len(app_values) > 1
            and "app_name" not in [str(item).lower() for item in dimensions]
            and not re.search(
                r"合计|总共|一共|整体|总和|总计|合起来|合并|加起来|加总|汇总",
                question or "",
            )
        ):
            dimensions = [*dimensions, "app_name"]
            ctx = retrieve.build_context(
                card, dimensions, kb, time_grains=ctx.time_grains,
            )

        # ---- [4] 时间换算 + 分区存在性检查 ----
        # 「月活」本身隐含一个完整自然月；没说时间时不能默认成昨天，否则会拿
        # 一天的活跃用户数冒充月活。显式说了时间（本月/上月/最近30天）就尊重原话。
        if card.metric in _MAU_METRICS and not (intent.time.expr or "").strip():
            intent.time.expr = "上月"
            note("time", "月活默认看上一个完整自然月")
        # 时间换算提到归因分支之前：它是纯计算，而归因要拿它算对照区间。
        time_slot = resolve_time_safe(intent, card, today)
        # 实际统计日期：区间轮记录完整区间（「近7天」→ 2026-09-19 到
        # 2026-09-25），前端「按原日期重查」才能按原区间复跑而不是收窄成
        # 单日；单日轮记录那一天。
        resolved_time = (
            f"{time_slot.range_start} 到 {time_slot.range_end}"
            if time_slot.is_range else time_slot.resolved
        )
        partition_key = card.partition.key
        # 日活是逐日指标：区间查询不按天分组时，count(distinct ssid) 得到的是
        # 「区间内活跃过的去重用户数」（30 天即 MAU），不是日活，也不能叫日均 DAU。
        # 用户没说「每天」时默认展开成日序列；要区间去重请看月活/MAU。
        if card.metric in _DAU_METRICS and time_slot.is_range and not ctx.time_grains:
            ctx.time_grains = ["day"]
            note("retrieve", "日活是逐日指标，区间查询按天展开；区间去重请用月活/MAU")
        if (
            card.metric in _DAU_METRICS and time_slot.is_range
            and any(grain != "day" for grain in ctx.time_grains)
        ):
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                final_answer=True,
                message=(
                    "日活只能按天看（逐日去重）；按周/月分组得到的是周活/月活，"
                    "不是日活。看周活/月活请直接问「周活」「月活/MAU」。"
                ),
            )
        if card.metric in _MAU_METRICS and not time_slot.is_range:
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                final_answer=True,
                message=(
                    "月活是区间去重指标，不能只看单日；单日活跃用户数请用日活。"
                ),
            )
        if card.metric in _MAU_METRICS and any(grain != "month" for grain in ctx.time_grains):
            return _result(
                ok=False, question=question, card=card, intent=intent, steps=steps,
                final_answer=True,
                message=(
                    "月活是区间去重值，不能按天/周拆开；看每天的活跃用户数请用日活。"
                ),
            )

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
                    optional_tables=card.optional_tables,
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
                    zero_when_missing=(
                        card.missing == "zero"
                        and (
                            # 区间查询即使带业务分组也要保留请求区间：退款这类
                            # 「某天可以没有发生」的口径，缺分区不能把整段查询
                            # 直接拒掉。分组结果里缺的日期不会凭空造行，但合计
                            # 按 0 计、缺口会写进分区说明。
                            time_slot.is_range
                            or (not ctx.dimensions and not ctx_group_dimension)
                        )
                    ),
                    hourly=card.partition.is_hourly,
                    timezone_name=card.partition.timezone,
                    is_cancelled=cancelled,
                    deadline=deadline,
                )
        except (PartitionNotReady, PartitionCheckUnavailable, QueryCancelled) as e:
            # 「没产出」和「查不出来」都对用户如实说，但**不能混成一句**：
            # 前者等一等就有，后者等多久都没有，得让人去看权限/表名/网络
            return _result(
                ok=False, question=question, message=str(e), card=card, intent=intent, steps=steps
            )
        # **缺分区按 0 计不是完整的免责说明**：分区缺失既可能是当天确实 0 笔，
        # 也可能是 ETL 没跑完。卡片口径里写了后果（退款按 0 计会让利润偏高），
        # 命中兜底路径时必须把它跟数字放在一起——只写「按 0 计」等于让用户
        # 自己猜这个 0 可不可信。文案取卡片「坑」里对应的一条，按卡片口径走。
        if card.optional_tables and "按 0 计" in partition_note:
            zero_caveats = [item for item in card.caveats if "按 0 计" in item]
            if zero_caveats:
                partition_note = "；".join([partition_note, *zero_caveats])
        # **分区存在 ≠ 数据写完**：查询窗口包含卡片时区里的「当前日」时，那一天的
        # 分区通常还在落数，此刻查到的只是一个会继续变化的快照（实测支付分区
        # 当天 02:01 仍在写入）。静默把它当完整日，等于给一个会变的数盖章。
        # 用注入的 today（测试/受控复算）或生产时区的今天作判据。
        reference_day = today or today_in(card.partition.timezone)
        if p_end >= format_partition(reference_day):
            zone = card.partition.timezone or "本地时区"
            incomplete_note = (
                f"查询窗口截至 {p_end}，包含{zone}的当前日 "
                f"{format_partition(reference_day)}；该日分区可能仍在写入，数据可能不完整"
            )
            partition_note = "；".join(
                part for part in (partition_note, incomplete_note) if part
            )
        if card.partition.is_hourly:
            # 日边界 → 当天 00~23 时；小时表不能只查 pt='yyyyMMdd'（不存在）。
            partition_clause = (
                f"{partition_key} >= '{p_start}00' AND {partition_key} <= '{p_end}23'"
            )
        else:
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
        # ③ 不可二次汇总的分量：跨多天默认只能给逐日。原话明确要“整段/整体”时，
        #    不能把它抹成日序列再当作回答——用户要的是区间汇总，而整段去重值
        #    需要在原始明细上重新去重。判据只看原话，不看模型给出的时间粒度：
        #    模型漏给或给「天」都不能改变「整体」是一个不能交付的区间汇总。
        if (
            conditions is None
            and p_start != p_end
            and card.is_multi_table
            and not ctx_group_dimension
            and multitable.non_additive_components(card)
            and _wants_whole_period(question)
        ):
            return _result(
                ok=False,
                question=question,
                message=(
                    multitable.unsupported_grain_reason(card, "month")
                    + "。要连续看可以按天分组，每天的（退款用户数 / 付费用户数）结果是可对账的；"
                    "区间整体值需要另走原始明细重算，本轮没有这条编译路径"
                ),
                card=card,
                intent=intent,
                steps=steps,
            )
        # 时间粒度（按月/按年…）的表达式由代码算好，交给模型照抄、护栏再核对一遍。
        # 单表才算：多表的粒度由关联规则决定（上面已经拦掉了）。
        time_expressions = [
            time_grain_sql(
                grain, partition_key, hourly=card.partition.is_hourly
            )[0]
            for grain in ctx.time_grains
        ]
        # 粒度列的别名也是代码造的：按天时它的值就是 pt（一串数字），
        # 不排除掉会被"发明指标"那道检查误伤
        grain_aliases = [
            time_grain_sql(grain, partition_key, hourly=card.partition.is_hourly)[1]
            for grain in ctx.time_grains
        ]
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
                    group_dimension=ctx_group_dimension,
                    allowed=allowed,
                    row_limit=row_limit,
                    attempt=attempt,
                    error_feedback=error_feedback,
                    approve=approve,
                    note=note,
                    deadline=deadline,
                    is_cancelled=cancelled,
                    structured=use_compiler,
                    plan_confirmed=conditions is not None,
                    previous_plan=(
                        previous.plan
                        if is_followup and previous and previous.metric == intent.metric else None
                    ),
                    required_platform=required_platform,
                    required_amount_filter=required_amount_filter,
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
                if error_feedback and "样例数据里没有" in error_feedback:
                    # fixture 缺表不是 SQL 写错，重试只会拿到同一句错误。
                    failure_message = (
                        "本地样例数据缺少这张表，无法完成查询；这不是 SQL 写错，"
                        "换真实数据源或补 fixture 后再试。"
                    )
                    break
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
        # 必需分量在某天为 NULL：分区可能存在但 0 行，或上游没有产出。compute 里的
        # coalesce 会把缺数当 0，利润/退款率会静默失真；必须在交付前停下。
        # 按产品/渠道分组时，**单个分组**没有支付或退款可能只是该产品当天确实
        # 没有事件，不能误判成数据缺口；但整侧分量在所有结果行里都是 NULL，说明
        # 本次查询窗口内这一侧一行都没有，仍是结构性缺数，必须拒绝。
        if card.is_multi_table:
            grouped = bool(ctx_group_dimension) or bool(entity_filters)

            def _component_has_rows(component) -> bool:
                """分量表在本次分区内是否**全局**有行。

                分组/实体路径下「整列 NULL」有两种可能：该产品当天确实没有
                支付/退款（合法，公式 coalesce 后可以是负数），或上游整侧 0 行
                （结构性缺数）。只在可疑时做一次 `SELECT 1 ... LIMIT 1` 探测：
                有行就保留结果，无行才拒绝。
                """
                probe = (
                    f"SELECT 1 AS present FROM {component.table} "
                    f"WHERE {partition_clause} LIMIT 1"
                )
                try:
                    frame = datasource.execute(
                        probe, is_cancelled=cancelled, deadline=deadline,
                    )
                except Exception as error:  # noqa: BLE001
                    logger.warning("分量覆盖探测失败，按有数据处理：%s", error)
                    return True
                return frame is not None and len(frame) > 0

            missing_required = []
            missing_but_covered: list[str] = []
            for component in card.components:
                if component.missing == "zero" or component.key not in result.columns:
                    continue
                index = result.columns.index(component.key)
                values = [row[index] for row in result.rows]
                if grouped:
                    missing = bool(values) and all(value is None for value in values)
                    if missing and _component_has_rows(component):
                        # 表里别的产品/别的实体有数，当前分组没有事件是业务事实。
                        missing = False
                        missing_but_covered.append(component.key)
                else:
                    missing = any(value is None for value in values)
                if missing:
                    missing_required.append(component.key)
            if missing_but_covered:
                note("guard", f"分量分组内缺数但表全局有数据：{'、'.join(missing_but_covered)}")
            if missing_required:
                note("guard", f"必需分量缺数：{'、'.join(missing_required)}")
                if grouped:
                    detail = (
                        f"必需分量 {'、'.join(missing_required)} 在本次查询的所有分组里都没有数据。"
                        f"整侧分量在查询区间内一行都没有，把缺数当成 0 会让结果静默失真，"
                        f"所以这次没有交付。请核对对应表的 ETL 产出后再查。"
                    )
                else:
                    detail = (
                        f"必需分量 {'、'.join(missing_required)} 在部分日期没有数据。"
                        f"分区可能存在但 0 行，也可能上游没有产出；"
                        f"把缺数当成 0 会让结果静默失真，所以这次没有交付。"
                        f"请核对对应表的 ETL 产出后再查。"
                    )
                return _result(
                    ok=False,
                    question=question,
                    message=detail,
                    sql=sql,
                    card=card,
                    intent=intent,
                    steps=steps,
                )
        # **原话里的筛选也算"有筛选"。** 只认 entity/plan 的话，「2026-09-25 新用户的
        # 退款金额」会走 `missing: zero` 把"筛选无命中"补成 0——那是把"没查到"
        # 冒充成"确认为 0"，与 commit 5343d20 的约定相反。
        has_extra_filters = (
            bool(entity_filters)
            or bool(getattr(intent, "filters", None))
            or bool(intent.plan and (intent.plan.filters or intent.plan.having))
        )
        # **有 HAVING 就不能补 0。** 补 0 的目的是把「缺行」显式化，但 HAVING 是在
        # 分组之后按汇总值过滤的：被 HAVING 排除的 0 行补回来，等于交付一个与用户
        # 条件矛盾的数字（「金额大于 5 的退款」里出现 0）。自然语言路径没有 plan，
        # 还要看执行 SQL 自己的 HAVING 段。
        has_having = bool(intent.plan and intent.plan.having) or has_having_clause(sql)
        if (
            not card.is_multi_table
            and card.missing == "zero"
            and not has_having
            and not has_extra_filters
            and not ctx.dimensions
            and not ctx_group_dimension
            and len(ctx.time_grains) <= 1
        ):
            zero_note = _zero_fill_single_table(
                result,
                card,
                grain=ctx.time_grains[0] if ctx.time_grains else "",
                partition_key=partition_key,
                start=p_start,
                end=p_end,
            )
            if zero_note:
                note("guard", zero_note)
                partition_note = "；".join(
                    part for part in (partition_note, zero_note) if part
                )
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
        # 多天查询的首句口径不能还写「当日」：那是单日定义，和实际区间矛盾。
        scope_definition = card.definition
        if p_start != p_end and "当日" in scope_definition:
            scope_definition = scope_definition.replace(
                "当日", f"统计区间 {p_start} 至 {p_end} 内"
            )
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
                scope_definition,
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
        # **数字前先写查询范围。** 回答经常被单独复制出去；只写分区字面量
        # （pt='20260925'）时，实体（haven）、分组（按产品）和附加筛选
        # （product_type='subscription'）只出现在正文末尾甚至完全不出现，
        # 看数字的人不知道这是"谁的、怎么分的、筛过什么"。
        scope_parts = [p_start if p_start == p_end else f"{p_start}~{p_end}"]
        for column, value in entity_filters.items():
            if isinstance(value, list):
                scope_parts.append(f"{column} IN ({', '.join(map(str, value))})")
            else:
                scope_parts.append(f"{column} = {value}")
        if dimensions:
            scope_parts.append("按 " + "、".join(dimensions))
        if extra:
            scope_parts.append("附加筛选 " + "、".join(extra))
        answer = f"查询范围：{' · '.join(scope_parts)}\n\n{answer}"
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
        if scope_definition != card.definition:
            # 多天查询改写了首句里的「当日」；把卡片口径原文留在正文里，
            # 方便对账的人看到原始定义（"当日"在区间查询里指区间内每一天）。
            answer += f"\n\n（卡片口径原文：{card.definition}）"
        if extra:
            # 口径被悄悄收窄这件事要写在**数字旁边**，不能只进过程日志：
            # 用户拿走的通常只是这段正文（粘进文档、转发到群里）。
            answer += (
                f"\n\n（附加筛选：{'、'.join(extra)}。这些条件不属于卡片固定口径，"
                "请核对是否符合本次查询要求。）"
            )
        if attribution_notice:
            answer += attribution_notice
        if card.metric in _DAU_METRICS | _MAU_METRICS:
            # 埋点表与 BytePlus OpenAPI 是两套计算源；不写这句，用户会把两个数
            # 当成同一个口径直接对账（dw_bot 文档实测允许个位数到 10% 级差异）。
            answer += (
                "\n\n（埋点事件口径：与 BytePlus OpenAPI 官方日活/月活使用不同计算源，"
                "人数可能有个位数到 10% 级差异；实时表昨日数据仍可能小幅回补，"
                "需要冻结口径时隔 1~2 天再取。）"
            )
        # 用户问「昨天一条退款都没有，正常吗」时，模型容易只说"无法判断"。
        # 退款卡片明确声明 missing: zero，单日零值本身就是正常波动；把这句话
        # 由代码补上，不依赖模型自己下结论。
        if (
            card.missing == "zero"
            and result.row_count == 1
            and card.metric in result.columns
            and re.search(r"正常|异常|有问题|故障", question or "")
        ):
            value = result.rows[0][result.columns.index(card.metric)]
            try:
                is_zero = value is None or float(value) == 0
            except (TypeError, ValueError):
                is_zero = False
            if is_zero:
                answer += (
                    "\n\n（某一天没有退款是正常波动，不代表取数或上游链路故障；"
                    "如果连续多天为 0，才需要排查分区产出。）"
                )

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


def _plan_filter_phrases(item: QueryFilter, label: str = "") -> set[str]:
    """`QueryConditions.to_intent` 与前端编辑器对同一个 plan 筛选的所有渲染形式。

    服务端 `to_intent` 用原始列名 + Python 值表示（`['haven', 'sitin']`）；前端
    `readConditionEditor` 用目录 label（如「产品名称（App）…」）+ JS 数组的逗号
    拼接（`haven,sitin`）。两种都是「已落实的同一个条件」的显示文字，折叠和
    「未消费筛选」核对只认一种就会把合法复跑判成额外筛选而零执行。
    """
    columns = {item.column}
    if label:
        columns.add(label)
    values: set[str] = set()
    if isinstance(item.value, list):
        values.add("[" + ", ".join(repr(value) for value in item.value) + "]")
        values.add(",".join(str(value) for value in item.value))
        values.add(", ".join(str(value) for value in item.value))
    elif item.value is not None:
        values.add(str(item.value))
    if not values:
        values.add("")
    return {
        f"明细筛选：{column} {item.op}" + (f" {value}" if value else "")
        for column in columns
        for value in values
    }


def _product_filter_label(card: MetricCard) -> str:
    """编辑器目录里产品列的显示文字（与 `web.catalog` 的 filter_options 同一份逻辑）。"""
    for column in card.entity_columns:
        if column.name == multitable.PRODUCT_DIMENSION:
            return column.desc or column.name
    return multitable.PRODUCT_DIMENSION


def _fold_product_plan(intent: Intent, card: MetricCard, kb: MetricCatalog) -> str:
    """把多表 plan 里的产品限定折叠成规范 entity；返回拒绝原因（空串 = 已折叠）。

    只接受**单个** `app_name =` 或 `app_name in (...)`：它和自然语言实体是同一个
    条件的两种入口，必须归一成同一份规范产品集合存回 entity。冲突、不认识的值、
    空集合、多个条件，以及 HAVING / 排序 / Top N / 其他列 / unsupported 都明确
    拒绝——静默忽略会让“只看 haven”变成全平台，而界面完全正常。
    """
    plan = intent.plan
    if plan is None:
        return ""
    if (
        plan.having
        or plan.limit is not None
        or plan.order_by != "metric"
        or plan.descending is not None
    ):
        return "该多表指标暂不支持汇总筛选、排序或 Top N，请清除这些条件后重试。"
    if plan.unsupported:
        # 模型没看懂的那部分限定同样不能静默丢：用户要的可能是渠道/平台限定，
        # 执行一个没带它的查询就是把「各渠道的退款率」换成总量回答。
        return (
            "该多表指标暂不支持这条计划里的限定条件"
            f"（未解析的部分：{plan.unsupported}），请去掉后重试。"
        )
    if not plan.filters:
        return ""
    support = multitable.product_capability(card, kb)
    if not support.enabled:
        return (
            "该多表指标暂不支持附加筛选，请清除这些条件后重试。"
            + (f"产品拆分当前不可用：{support.reason}。" if support.declared else "")
        )
    if len(plan.filters) > 1:
        return "该多表指标只支持一个产品限定条件，请合并成一个等值或 in 条件。"
    item = plan.filters[0]
    if item.column.lower() != multitable.PRODUCT_DIMENSION or item.op not in ("=", "in"):
        return (
            f"该多表指标只支持按产品（{multitable.PRODUCT_DIMENSION}）等值或 in 限定，"
            f"收到的是「{item.column} {item.op}」。"
        )
    raw: list[str] = []
    parts = item.value if isinstance(item.value, list) else [item.value]
    for part in parts:
        if part is None:
            continue
        # 编辑器给 in 传列表，但历史条件或手工提交可能是逗号连接的单个字符串；
        # 产品取值本身是 slug，不含逗号，拆开不会误伤。
        for value in re.split(r"[,，、]", str(part)):
            value = value.strip()
            if value:
                raw.append(value)
    if not raw:
        return "产品限定不能是空集合，请明确要查哪个产品。"
    values: list[str] = []
    for value in raw:
        try:
            entry = kb.resolve_entity("app", value)
        except KnowledgeBaseError:
            return f"不认识的产品「{value}」，请用实体字典里的产品名。"
        filters = entry.as_filter(default_column=multitable.PRODUCT_DIMENSION)
        values.append(str(filters.get(multitable.PRODUCT_DIMENSION, "")))
    values = [value for value in dict.fromkeys(values) if value]
    if not values:
        return "产品限定解析后是空集合，请明确要查哪个产品。"
    if intent.entity is not None and intent.entity.value:
        try:
            existing = resolve_entity(intent.entity, kb)
        except KnowledgeBaseError as error:
            return str(error)
        current = existing.get(multitable.PRODUCT_DIMENSION, [])
        current = [current] if isinstance(current, str) else list(current)
        if {str(value) for value in current} != set(values):
            return (
                "同一句话给两套不一致的产品限定：实体选择的是"
                f"「{'、'.join(map(str, current))}」，查询参数给的是「{'、'.join(values)}」。"
                "请只保留一套。"
            )
    intent.entity = EntitySlot(
        type="app", value=values[0] if len(values) == 1 else values
    )
    # `QueryConditions.to_intent` 会把 plan.filters 渲染成「明细筛选：…」短语放进
    # intent.filters；已折叠成 entity 的那条要一起摘掉，否则下面「多表指标不支持
    # 附加筛选」的通用拒绝会拦下这次**本来合法**的复跑。编辑器提交的短语用目录
    # label、逗号拼接的 in 值，与服务端渲染不是同一种文字，两种都按同一套渲染集合对摘。
    folded = _plan_filter_phrases(item, _product_filter_label(card))
    intent.filters = [phrase for phrase in intent.filters if phrase.strip() not in folded]
    plan.filters = []
    return ""


def _entity_filter_error(filters: dict[str, str | list[str]], card: MetricCard, kb: MetricCatalog) -> str:
    """实体过滤落不到这张卡片上时，给一句人话；能落上返回空字符串。

    判"落不下"而不是"猜一个列名去试"，是因为这条链路上静默错数的代价比拒答高：
    用户以为在看 haven 的数，实际是全平台的数，界面上一模一样。
    """
    if not filters:
        return ""
    conditions = "、".join(f"{col} = '{value}'" for col, value in filters.items())

    if card.is_multi_table:
        # 多表卡片的 SQL 由 multitable 拼装。本轮只开放经过双侧核对的产品维度；
        # 其余实体（渠道、平台）仍然落不下来——静默丢掉就等于换了个口径回答。
        if any(str(col).lower() == "is_new_user" for col in filters):
            # 两侧 is_new_user 定义不同：先确认人群归属，执行 0 次。
            return (
                "「新用户」在组合指标的两张表里口径不同：支付表按支付日、"
                "退款表按退款日定义。按新用户筛选退款率需要先确认人群归属"
                "（按支付日还是退款日判新老），本次没有执行取数；"
                "确认后请分别查询两张单表指标。"
            )
        support = multitable.product_capability(card, kb)
        if support.enabled and set(filters) <= {multitable.PRODUCT_DIMENSION}:
            return ""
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
    definition: str = "",
) -> str:
    """[8a] 解读。**永不抛异常**——它跑在并发里，异常会污染另一条线的结果。

    数已经查到了，解读写不出来不该把数也丢掉，所以降级链是
    "模型解读 → 代码拼的数字摘要 → 一句如实说明"。
    `definition` 是多天查询改写后的口径说明（把"当日"换成统计区间）。
    """
    card_definition = definition or card.definition
    is_distinct_count = _is_distinct_count_card(card)
    # 汇总许可与 SQL 层读同一判定（multitable.metric_row_additivity）：
    # 普通 SUM 可以给合计；平均值、去重计数、比率等不可加度量只给逐行、
    # 极值与范围说明。常规解读、确定性摘要与降级分支共用同一个 can_sum。
    can_sum, _sum_reason = multitable.metric_row_additivity(card)
    # 「不可加」是业务事实还是当前白名单没证明：措辞不同，判定跟 SQL 层同源。
    additivity_unproven = multitable.unproven_additivity(card)
    if result.truncated:
        # **截断结果不交给模型解读**。提示词约束挡不住「全量退款率为 15%」这类
        # 虚假整体结论——模型（含桩和弱模型）照样会把已展示行的数写成全量。
        # 复用确定性摘要：正文只描述已展示的行，任何解读都进不了最终回答。
        note("interpret", "结果被截断，使用确定性摘要（不交给模型解读）")
        return interpret.build_headline(
            result, card_definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count, can_sum=can_sum,
            additivity_unproven=additivity_unproven, truncated=True,
        )
    # 不可二次汇总的多行结果（逐日去重人数等）**不交给模型解读**：
    # 模型很容易把“逐日相加”或“取平均”写成一个看着正常的整体值，而
    # 降级分支以前也会走同一个 build_headline。这里只用确定性摘要：
    # 日值、行数、最高/最低，并明确不给整体。
    if card.is_multi_table and result.row_count > 1 and multitable.non_additive_components(card):
        note("interpret", "分量未证明可跨组相加，使用确定性逐行摘要")
        return interpret.build_headline(
            result, card_definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count, can_sum=can_sum,
            additivity_unproven=additivity_unproven, truncated=result.truncated,
        )
    if card.is_multi_table and result.row_count > 1 and ratio[0] and ratio[1] is None:
        # 组合卡比率整体值无法证明（公式拆不出安全形状）：模型解读会把行值
        # 相加/取平均写成假整体，复用确定性摘要保证正文只给逐行与极值。
        note("interpret", "比率整体值无法证明，使用确定性逐行摘要")
        return interpret.build_headline(
            result, card_definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count, can_sum=can_sum,
            additivity_unproven=additivity_unproven, truncated=result.truncated,
        )
    if card.is_multi_table and result.row_count > 1 and not can_sum:
        # 非比率公式不可跨行相加（`pay * refund` 这类非线性形状）：行和不是
        # 整体，模型解读照样会写出「整个区间合计 9000」这类假结论——同样
        # 只用确定性摘要。已证实的金额/线性公式与标准比率仍保留正常解读。
        note("interpret", "公式不可跨行相加，使用确定性逐行摘要")
        return interpret.build_headline(
            result, card_definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count, can_sum=can_sum,
            additivity_unproven=additivity_unproven, truncated=result.truncated,
        )
    try:
        text = interpret.interpret(
            question,
            result,
            card_definition,
            llm,
            model,
            measure_name=card.metric,  # 用指标名认出哪一列是度量
            # 比率指标多行时不能求和——要给 sum(分子)/sum(分母)，
            # 拿不到分子分母列就退成"逐行如下"，总之不能给假数
            is_ratio=ratio[0],
            ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count,
            can_sum=can_sum,
            truncated=result.truncated,
        )
        note("interpret", "解读完成")
        return text
    except Exception as e:  # noqa: BLE001
        logger.warning("解读失败，降级为只给数字：%s", e)
        note("interpret", f"解读失败，本次只给数字：{public_error_text(e, 120)}")
    try:
        return interpret.build_headline(
            result, card_definition, card.metric, is_ratio=ratio[0], ratio_columns=ratio[1],
            is_distinct_count=is_distinct_count, can_sum=can_sum,
            additivity_unproven=additivity_unproven, truncated=result.truncated,
        )
    except Exception as fallback_error:  # noqa: BLE001
        # 连"只给数字"都失败了。**数必须交付**：这里是最后一道，
        # 再让异常穿透出去，用户拿到的是"取数过程中出错"——已经查到的数
        # 连同图表一起丢掉，正好违反这段代码自己的承诺。
        logger.warning("兜底的数字摘要也失败了：%s", fallback_error)
        return (
            f"{card_definition}：查询成功（{result.row_count} 行），"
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


def _ratio_hint(
    card: MetricCard, result: QueryResult,
) -> tuple[bool, tuple[str, str] | interpret.FormulaOverall | None]:
    """这个度量是不是比率？是的话能不能算出有意义的整体值？

    返回 (是不是比率, 整体值说明)。表达式的写法千差万别：
    `refund / payment` 的分子分母就是结果里的列，能算 sum(分子)/sum(分母)；
    而 `sum(revenue) / nullif(sum(spend), 0) AS ug_roas` 的分子分母是聚合式子，
    结果里只有一列 roas。两种都**是**比率，都不能跨行相加——
    区别只是后者算不出整体值，那就退成"逐行如下"。

    多表组合卡按**声明的公式**拆：两侧各自要能拆成「系数 × 分量 + 常数」的
    线性形式（`2 * coalesce(refund, 0) / nullif(payment, 0)` 整体是
    2×sum(refund)/sum(payment)，不是把行值 0.2/0.4/1.2 相加）；拆不出来
    （嵌套除号、两侧乘积等）就无法证明整体可算，退成逐行与范围。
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
    if card.is_multi_table and multitable.non_additive_components(card):
        # 关联阶段已经是预聚合，但分量本身不可二次求和（count(distinct)、
        # sum(distinct)、平均值等）。这时“按天相加”与“整段重算”同样不一致，
        # 不能因为 pre_aggregate=True 就给整体值。
        return True, None
    numerator, _, denominator = (part.strip() for part in expression.partition("/"))
    if card.is_multi_table:
        # 多表卡片的分子/分母是分量 key，结果里一定有这两列；表达式可能套了
        # coalesce / nullif / 系数（如 `2 * coalesce(refund, 0) / nullif(payment, 0)`），
        # 不能只做字符串匹配，否则会把整体值按错公式算出来。
        known = [component.key for component in card.components]
        forms = multitable.ratio_linear_forms(expression, set(known))
        if forms is not None:
            num_terms, den_terms = forms
            columns = set(result.columns)
            keys = {key for key in (*num_terms, *den_terms) if key}
            if all(key in columns for key in keys):
                if (
                    len(num_terms) == 1
                    and len(den_terms) == 1
                    and "" not in num_terms
                    and "" not in den_terms
                    and next(iter(num_terms.values())) == 1.0
                    and next(iter(den_terms.values())) == 1.0
                ):
                    # 两边都是单分量且系数为 1：老形态 (分子列, 分母列)，
                    # sum(分子)/sum(分母) 就是公式在区间分量聚合上的值。
                    return True, (next(iter(num_terms)), next(iter(den_terms)))
                # 带系数/常数/多分量：整体值按公式在区间分量聚合上重算。
                # 连同原样函数形状的节点一起给摘要层：`nullif(x, 0)` 摊平成
                # 线性系数后会丢掉「整段 x 为 0 时给 NULL」的空值规则
                # （Q4：`nullif(refund - payment, 0)` 整段相抵时是 NULL，
                # 线性重算会给出 0），整体值必须按节点重算。
                nodes = multitable.ratio_formula_nodes(expression)
                return True, interpret.FormulaOverall(
                    numerator=tuple(sorted(num_terms.items())),
                    denominator=tuple(sorted(den_terms.items())),
                    numerator_node=nodes[0] if nodes else None,
                    denominator_node=nodes[1] if nodes else None,
                )
        # 表达式拆不出可证明的形状：整体值不能按区间分量聚合重算，
        # 退成「逐行如下」，绝不给一个看着正常的假整体。
        return True, None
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
