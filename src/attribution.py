"""归因：把「为什么跌」拆成「哪些维度各变了多少」。

照思语 `data-insight` 的做法（见 `reference/siyu/02-agent-impl/data_insight/prompt.py`）：

- **归因写死在固定结构里**，不让模型自由探索——「按维度拆解」是必做的一步，不是选项
- **取数权力限死**：每一次查询都走卡片 + 现有十二类护栏，模型不能自己写 SQL
- 执行规则第一条照抄：结论必须有真实数据支撑，不臆测；**数据不足时明确说明**

**与 qiuliwa 其他取数路径不同的一点**：这条路径把查询结果交给模型、**由模型写报告
（含数字）**。这是明确选的——照 siyu。其他路径仍然是「数字由代码写、模型不复述」
（见 `src/interpret.py` 的模块说明），归因这条放开。代码仍然负责：查哪些数、
数据怎么对齐、口径块与工具调用明细。

查询计划是 `2 + 2×维度数` 条：本期总计、对照总计，然后每个维度各查本期与对照期。

**为什么不是"一个窗口跨两期、按时间粒度分组"**（那样只要 `1 + 维度数` 条，更省）：
对去重计数指标是**错的**。按天分组再求和，`count(distinct user_id)` 会把 27 天里
活跃 3 天的用户算成 3 个——而 qiuliwa 真的有这类卡片（`knowledge/metrics/sitin.md`
的付费用户数 `pay_uv`、通话付费人数 `call_payers` 都是 `count(distinct ...)`）。
而且从卡片声明里判不出哪些是去重计数，判错就是"看着正常的错数"。
每期各查一次对 sum / count / count distinct / 比率**全都正确**。
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from src import interpret
from src.llm import LLMClient
from src.models import MetricCard, QueryRecord, QueryResult

logger = logging.getLogger(__name__)

KIND_CURRENT_TOTAL = "本期总计"
KIND_BASELINE_TOTAL = "对照总计"
KIND_CURRENT_DIM = "维度拆解"
KIND_BASELINE_DIM = "对照拆解"

SYSTEM = "你是数据分析师。你只根据给出的数据说话，不补充数据以外的信息。"

PROMPT = """写一份指标变化的归因分析报告。

【用户问题】{question}
【指标】{metric}
【口径】{definition}
【分析范围】本期 {current_label}，对照期 {baseline_label}
{material}

【输出格式】（**照这个结构写**，markdown；页面会把它渲染成标题和真表格）
（下面用「」标出的是**示范内容，换成你自己的**——它只是位置提示，别照抄字面）

## 「指标名」「现象」分析

**「一句话摘要」**：当期数值、变化量与变化率，以及最关键的那一条判断。
示范：9月13日 DAU 为 1,915，单日 +7.1%，次日回落 10.1%——这是一次买量带动的脉冲。

### 一、「这一节的结论」示范：新用户是冲高主因，老用户平稳

| 维度值 | 本期 | 对照期 | 变化 | 贡献度 |
| --- | --- | --- | --- | --- |
| 示范行 | … | … | … | … |

- 要点一：变化量级（绝对值 + 百分比 + 对总变化的贡献度）
- 要点二：落点（这一项占总量多少、排第几、是不是主因）

### 二、「第二个维度的结论」（同上，**每个维度一小节**，按上面的数据依次往下写）

### ✅ 综合结论

1. 主要来源：…
2. 是集中还是普遍：…
3. 交叉判断：…
4. 数据答不了什么、还需要什么：…

### 工具调用明细

| 类型 | 内容 | 影响 |
| --- | --- | --- |
| 本期总计 | 「指标名」 | 本期的值 |
| 对照总计 | 「指标名」 | 对照期的值 |
| 维度拆解·「维度名」 | 「这一维查的是什么」 | 这一维变化最大的那一项及其变化量 |

【要求】
- **小节标题必须是结论**（「新用户是冲高主因」），不是中性的「按新老用户拆解」——
  读者扫一眼标题就该知道答案
- **数值一律保留两位小数**，不要输出长浮点（不要出现 0.00252801 这种）
- 表格第一行是表头，第二行是 `| --- |` 分隔行，之后每个数据行都以 | 开头
- **结论必须有上面的数据支撑。** 不要编造数据里没有的因果关系——
  「因为做了活动」「因为竞品上线」这类没有数据支撑的话不许写
- 「贡献度」这类需要计算的量，自己算出来；算不出来（比如对照期为 0、或者指标本身
  是比率不能相加）就说明算不了，不要硬给一个数
- **贡献度 = 该维度变化 ÷ 总体变化**，符号跟着变化量走（这一项在降就写负、
  在涨就写正），这样「谁把总数拉下来了」一眼能看出来
- 数据不足以下结论时，直接说「数据不足以判断」，并说明缺什么
- 用户问的原因如果这两期数据答不了，如实说清答不了，不要换一个能答的问题糊弄过去
- 只输出报告正文，不要额外的解释"""


# 没有对照期时**换一套格式**：不能拿上面那套去套。
# 实测过的坏结果：模板里写死了「本期 | 对照期 | 变化 | 贡献度」四列，模型照抄，
# 每一格填「无数据 / 算不了」——用户拿到一份满是"算不了"的报告，
# 比直接说"这两期比不了"更糟：它看起来像出了结果。
PROMPT_NO_BASELINE = """写一份指标现状的拆解报告（**这次没有对照期**）。

【用户问题】{question}
【指标】{metric}
【口径】{definition}
【统计范围】本期 {current_label}；对照期：**没取到**（{baseline_label}）
{material}

【重要】这次**只有本期的数**，没有对照期，所以：
- **不要写「变化」「变化率」「贡献度」**，也不要写对照期的列——没有的东西不许编
- 报告要回答的是「这个数由什么构成、集中在哪里」，**不是**「为什么变」
- **开篇第一句就说清**：没能取到对照期数据，所以这次只能给本期的构成，
  给不了「为什么涨/跌」；并说明对照期为什么没取到（材料里有）

【输出格式】（照这个结构写，markdown；页面会把它渲染成标题和真表格）
（下面用「」标出的是**示范内容，换成你自己的**）

## 「指标名」现状拆解（缺少对照期）

**「一句话摘要」**：本期总量是多少、由几块构成、最集中的是哪一块。
并在这一句后面说明：本次没有对照期数据，因此不做变化归因。

### 一、「这一节的结论」示范：近一半收入来自 android 平台

| 维度值 | 本期 | 占比 |
| --- | --- | --- |
| 示范行 | … | … |

- 要点一：量级（绝对值 + 占比）
- 要点二：集中度（头部几项占了多少、长尾多长）

### 二、「第二个维度的结论」（同上，**每个维度一小节**）

### ✅ 综合结论

1. 构成：这个数主要由什么组成
2. 集中度：头部还是长尾
3. **为什么变：答不了**——缺对照期数据，补上之后才能做归因

### 工具调用明细

| 类型 | 内容 | 影响 |
| --- | --- | --- |
| 本期总计 | 「指标名」 | 本期的值 |
| 维度拆解·「维度名」 | 「这一维查的是什么」 | 这一维占比最大的一项及其数值 |

【要求】
- **数值一律保留两位小数**，不要输出长浮点
- 表格第一行是表头，第二行是 `| --- |` 分隔行，之后每个数据行都以 | 开头
- **不要编造数据里没有的因果关系**，「因为做了活动」这类没有数据支撑的话不许写
- 只输出报告正文，不要额外的解释"""


@dataclass(frozen=True)
class QueryRequest:
    """一次归因查询要查什么。调用方负责把它翻成 SQL（含分区、实体过滤、护栏）。"""

    kind: str
    content: str  # 给用户看的一句话：指标 · 按什么拆 · 哪一段
    period: str  # "current" | "baseline"
    dimension: str | None = None  # None = 不分组（总计）


@dataclass
class PeriodQuery:
    """一次查询的结果。ok=False 时 error 说明原因，rows 为空。"""

    ok: bool = True
    error: str = ""
    sql: str = ""
    impact: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    #: 结果被截断（顶到行数上限，或模型自己写了 LIMIT）。维度拆解被截断最危险：
    #: 少了几个维度值，分项就加不到总数，而模型很可能写成「其余可忽略」。
    truncated: bool = False


@dataclass
class Outcome:
    """归因的产物。message 是给用户看的回答（模型写的报告，或降级后的数据）。"""

    ok: bool = True
    message: str = ""
    records: list[QueryRecord] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


@dataclass
class _DimRow:
    """一个维度的拆解结果。

    `baseline_ok` 必须是**每个维度各自**的：某一维度的对照期查询失败时，
    不能因为"两期总计都拿到了"就给这一节印一列"未出现"——那读起来是
    "这个值上期不存在"，而实际是没查，两件事完全不同。
    """

    name: str
    label: str
    current: dict[str, Any] = field(default_factory=dict)
    baseline: dict[str, Any] = field(default_factory=dict)
    baseline_ok: bool = False
    truncated: bool = False


def _format(value: Any) -> str:
    return interpret.format_number(value)


def _as_result(query: PeriodQuery) -> QueryResult:
    """把一次查询包装成 QueryResult，好复用 `interpret` 那套"找度量列/标签列"的判据。

    不自己再写一遍：那条判据（优先按指标名匹配列名，匹配不上才退回第一个数值列，
    **不能取最后一个**）是防"把笔数当金额求和"的，只该有一份。
    """
    return QueryResult(
        sql=query.sql,
        table="",
        partition="",
        columns=query.columns,
        rows=query.rows,
        row_count=query.row_count,
    )


def _measure_value(query: PeriodQuery, card: MetricCard) -> Any:
    """一次查询里的度量值（单行时取那个数）。多行说明分组没生效，宁可不给数。"""
    if not query.ok or query.row_count != 1:
        return None
    measure, _ = interpret.measure_and_label_columns(_as_result(query), card.metric)
    if measure is None:
        return None
    return query.rows[0][measure]


def _dimension_rows(query: PeriodQuery, card: MetricCard) -> dict[str, Any]:
    """把一个维度查询的结果读成 {维度值: 度量值}。"""
    if not query.ok or not query.rows:
        return {}
    measure, labels = interpret.measure_and_label_columns(_as_result(query), card.metric)
    if measure is None or not labels:
        return {}
    label_index = labels[0]
    out: dict[str, Any] = {}
    for row in query.rows:
        key = "" if row[label_index] is None else str(row[label_index])
        out[key] = row[measure]
    return out


def _short_label(desc: str, name: str) -> str:
    """维度的小标题。

    卡片的 `desc` 是写给模型看的**完整说明**（"通话类型：VIDEO_CALL 真人视频，
    MOCK_VIDEO 模拟或数字人"这种），整段拿来当标题会糊成一片、表头也放不下。
    取它开头的短名（冒号/括号之前那截），取不到就退回列名。
    """
    head = re.split(r"[：:（(]", (desc or "").strip(), maxsplit=1)[0].strip()
    return head or name


def _sort_keys(
    keys: list[str],
    current_rows: dict[str, Any],
    baseline_rows: dict[str, Any],
    with_baseline: bool,
) -> list[str]:
    """按变动幅度降序——归因报告要"谁动得最多"排前面。

    模型当然可以自己排，但把最相关的放前面能明显提高它抓重点的准确率，
    而且**排序是确定性的**、不依赖模型理解。没有对照期时按本期的量级排。
    """

    def magnitude(key: str) -> float:
        current = _numeric(current_rows.get(key))
        if not with_baseline:
            return abs(current) if current is not None else -1.0
        baseline = _numeric(baseline_rows.get(key))
        if current is None and baseline is None:
            return -1.0
        return abs((current or 0.0) - (baseline or 0.0))

    return sorted(keys, key=magnitude, reverse=True)


def build_material(
    *,
    card: MetricCard,
    current_label: str,
    baseline_label: str,
    current_total: Any,
    baseline_total: Any,
    breakdown: list[_DimRow],
    with_baseline: bool = True,
    queries: list[QueryRecord] | None = None,
) -> str:
    """把查到的数整理成给模型看的材料。

    **总计由代码给**，不让模型把维度值加起来当总数——那正好是 `count(distinct)`
    会算错的地方（各维度去重之后相加 ≠ 整体去重）。这两期总计是模型算贡献度的分母。

    `with_baseline` 管两期总计；**每个维度还有自己的 `baseline_ok`**：
    某一维度的对照期没取到时，那一节只给本期一列。没有对照期却照样印一列"未出现"，
    读起来像"这个值上期不存在"，而实际是没查——两件事完全不同，
    模型会据此编出"本期新增了某来源"这种因果。
    """
    lines = [f"【本期总计】{_format(current_total)}"]
    if with_baseline:
        lines.append(f"【对照期总计】{_format(baseline_total)}")
    lines.append("")
    for row in breakdown:
        title = f"按 {row.label}（{row.name}）" if row.label != row.name else f"按 {row.name}"
        lines.append(f"【{title}】")
        if not row.current:
            lines.append("（这个维度没查到数据）")
            lines.append("")
            continue
        compare = with_baseline and row.baseline_ok
        keys = list(row.current)
        if compare:
            keys.extend(key for key in row.baseline if key not in row.current)
        keys = _sort_keys(keys, row.current, row.baseline, compare)
        lines.append(f"{row.name} | 本期 | 对照期" if compare else f"{row.name} | 本期")
        for key in keys:
            current = row.current.get(key)
            shown_key = key or "（空值）"
            values = f"{'未取到' if current is None else _format(current)}"
            if compare:
                baseline_value = row.baseline.get(key)
                values += f" | {'未出现' if baseline_value is None else _format(baseline_value)}"
            lines.append(f"{shown_key} | {values}")
        if with_baseline and not row.baseline_ok:
            lines.append("（这一维度没取到对照期数据，所以只给本期——不要当成「上期不存在」）")
        if row.truncated:
            lines.append(
                "（**这个维度的结果被截断了，上面不是全部取值**——"
                "分项加起来会小于总计，不要据此说「其余可忽略」）"
            )
        lines.append("")
    if queries:
        # 给模型一张"这次到底跑了哪些查询"的清单，它要照它写报告末尾那张「工具调用明细」表。
        # 清单只给**事实**（类型、查了什么），"影响"那一列由模型按上面查到的数自己填。
        #
        # 把这句要求挂在清单**旁边**而不是只写在格式说明里：格式说明在 prompt 末尾，
        # 而这段材料很长，光靠末尾一句话模型会漏写（实测漏过一次）。
        lines.append("【本次执行的查询】（报告末尾的「工具调用明细」表**照这些行写**，")
        lines.append("「影响」列填上面查到的对应数值——**这几行一条都不能少**）")
        lines.append("类型 | 内容")
        for record in queries:
            lines.append(f"{record.kind} | {record.content}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _direction(delta: float) -> str:
    if delta > 0:
        return "up"
    if delta < 0:
        return "down"
    return ""


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def run(
    *,
    question: str,
    card: MetricCard,
    premise: str,
    entity_filters: dict[str, str],
    current_label: str,
    baseline_label: str,
    run_query: Callable[[QueryRequest], PeriodQuery],
    current_days: int | None = None,
    baseline_days: int | None = None,
    llm: LLMClient | None = None,
    model: str = "",
    max_queries: int = 20,
    deadline_seconds: float = 180.0,
    note: Callable[[str, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Outcome:
    """跑一次归因。`run_query` 由调用方提供（它才知道分区、实体过滤、护栏怎么接）。

    预算到点或客户端断开时**停止发起新查询**，用已经拿到的数出结论——
    半份归因比一句"失败了"有用，但必须写清只拆到了哪里。
    """
    emit = note or (lambda step, message: None)
    is_cancelled = cancelled or (lambda: False)
    started = clock()
    outcome = Outcome()
    #: 每条因预算/断线没发出去的查询，它被拦下的原因（要写进正文，不能只说"没取到"——
    #: 那读起来像数据问题，实际是预算问题）
    skip_reason = ""

    def blocked() -> str:
        if is_cancelled():
            return "客户端已断开"
        if len(outcome.records) >= max_queries:
            return f"查询数已达上限 {max_queries} 条"
        if clock() - started > deadline_seconds:
            return f"耗时已达上限 {deadline_seconds:.0f} 秒"
        return ""

    def fire(request: QueryRequest) -> PeriodQuery | None:
        nonlocal skip_reason
        reason = blocked()
        if reason:
            skip_reason = reason
            return None
        query = run_query(request)
        outcome.records.append(
            QueryRecord(
                kind=request.kind,
                content=request.content,
                impact=query.impact,
                sql=query.sql,
                ok=query.ok,
                error=query.error,
            )
        )
        return query

    def why(query: PeriodQuery | None) -> str:
        """这条没取到时，原因是什么——失败的写失败原因，被拦下的写预算原因。"""
        if query is None:
            return skip_reason or "本次没能取到"
        return query.error or "本次没能取到"

    # ---- 维度清单：只能来自卡片声明（照思语的 group_by_columns 白名单）----
    pinned = [c for c in card.entity_columns if c.name in entity_filters]
    if pinned:
        outcome.notices.append(
            "按 " + "、".join(c.name for c in pinned) + " 的拆解已跳过"
            "（你已经在问题里限定了这一项，再按它拆只会得到一行）"
        )
    # 没有可拆维度就不做归因——**调用方本来就会拦住这种情况**（见 `_run_impl`），
    # 这里只是不让它悄悄产出一份空报告。
    #
    # 为什么不做"退回时间维度"：两期的"天"对不齐（本期 9/24 对对照期 8/24 没有可比性），
    # 按天拆出来的对照表会变成每行只有本期有数；而多表卡片的 SQL 本来就是每天一行、
    # 指标是比率，「区间总计」不是一个能直接查出来的数。硬做两种情况都会得到
    # **看起来正常但错的对比**，那正是这套东西一直在防的失败。
    plan = [
        (c.name, _short_label(c.desc, c.name))
        for c in card.entity_columns
        if c.name not in entity_filters
    ]
    if not plan:
        return Outcome(
            ok=False,
            message=(
                f"「{card.qualified}」没有声明可拆的维度，归因做不了。"
                f"要按产品 / 渠道拆的话，需要先在 knowledge/metrics 里"
                f"给这张卡片加 entity_columns"
            ),
        )

    emit("attribution", f"准备归因：本期 {current_label}，对照期 {baseline_label}")

    # ---- 两期总计（对照期那两条拿不到就退回只给本期）----
    total_content = f"{card.metric} · {current_label}"
    current = fire(
        QueryRequest(kind=KIND_CURRENT_TOTAL, content=total_content, period="current")
    )
    if current is None or not current.ok:
        return Outcome(
            ok=False,
            message=f"本期数据没取到，归因做不了。原因：{why(current)}",
            records=outcome.records,
            notices=outcome.notices,
        )
    current_total = _measure_value(current, card)
    if current_total is None:
        # 查询成功、但没拿到一个数。**先判 0 行**：那才是"这个区间没有数据"，
        # 而多行是"模型给汇总查询加了分组"。两种诊断说反了会把维护者引去改错地方。
        if current.row_count == 0:
            detail = "这个区间里没有数据。"
        else:
            detail = (
                f"这次查询返回了 {current.row_count} 行，本该是一行汇总——"
                f"卡片声明的维度可能有问题。"
            )
        return Outcome(
            ok=False,
            message=f"本期（{current_label}）没查到 {card.metric} 的值，归因做不了。{detail}",
            records=outcome.records,
            notices=outcome.notices,
        )

    baseline = fire(
        QueryRequest(
            kind=KIND_BASELINE_TOTAL,
            content=f"{card.metric} · {baseline_label}",
            period="baseline",
        )
    )
    baseline_total = _measure_value(baseline, card) if baseline is not None else None
    has_baseline = baseline is not None and baseline.ok and baseline_total is not None
    if not has_baseline:
        # 失败和"因预算没发出去"都会走到这里，两种都得说，否则报告里少掉整个对比
        # 而用户不知道为什么
        outcome.notices.append(
            f"对照期数据没取到（{why(baseline)}），"
            f"这份归因只给本期的量级，没有变化率与贡献度"
        )
    elif current_days and baseline_days and current_days != baseline_days:
        # 月份长度本来就不同（3 月 31 天对 2 月 28 天），或者某一期的分区回退缩短了。
        # **必须说出来**：材料里的区间标签带了天数，模型和用户都得知道差值里
        # 有一部分是日历造成的，不能整个当成业务结论。
        outcome.notices.append(
            f"两期长度不同（本期 {current_days} 天、对照期 {baseline_days} 天）——"
            f"变化里有一部分是日历造成的，不是业务造成的，下结论时请把这一点说清"
        )

    # ---- 逐维度 × 逐期 ----
    breakdown: list[_DimRow] = []
    for name, desc in plan:
        row = _DimRow(name=name, label=desc)
        current_rows = fire(
            QueryRequest(
                kind=KIND_CURRENT_DIM,
                content=f"{card.metric} · 按{desc} · {current_label}",
                period="current",
                dimension=name,
            )
        )
        if current_rows is None or not current_rows.ok:
            outcome.notices.append(f"按 {desc} 的拆解没取到（{why(current_rows)}）")
            breakdown.append(row)
            continue
        row.current = _dimension_rows(current_rows, card)
        row.truncated = current_rows.truncated
        if has_baseline:
            baseline_rows = fire(
                QueryRequest(
                    kind=KIND_BASELINE_DIM,
                    content=f"{card.metric} · 按{desc} · {baseline_label}",
                    period="baseline",
                    dimension=name,
                )
            )
            if baseline_rows is not None and baseline_rows.ok:
                row.baseline = _dimension_rows(baseline_rows, card)
                row.baseline_ok = True
            else:
                outcome.notices.append(f"按 {desc} 的对照期没取到（{why(baseline_rows)}）")
        breakdown.append(row)

    if skip_reason:
        # 数的是**真拿到本期数的**维度，不是"尝试过的"维度——后者会给一份完整报告
        # 挂上"只拆了 N 个维度"的假警报，也会在确实没拆成时把数字说大
        got = sum(1 for row in breakdown if row.current)
        outcome.notices.append(
            f"因{skip_reason}，{len(plan)} 个维度里只拆到了 {got} 个"
        )
    emit("attribution", f"归因查询完成，共 {len(outcome.records)} 次")

    # ---- 用户的假定方向 vs 实际方向 ----
    actual = ""
    delta = None
    current_value = _numeric(current_total)
    baseline_value = _numeric(baseline_total) if has_baseline else None
    if current_value is not None and baseline_value is not None:
        delta = current_value - baseline_value
        actual = _direction(delta)
    if premise and actual and premise != actual:
        outcome.notices.append(
            f"你说的是「{'涨' if premise == 'up' else '跌'}」，"
            f"但这两期的实际方向是「{'涨' if actual == 'up' else '跌'}」——"
            f"下面按实际数据说"
        )

    material = build_material(
        card=card,
        current_label=current_label,
        baseline_label=baseline_label,
        current_total=current_total,
        baseline_total=baseline_total,
        breakdown=breakdown,
        with_baseline=has_baseline,
        queries=outcome.records,
    )

    # ---- 报告由模型写（照 siyu）；写不出来时数不能丢 ----
    report = ""
    if is_cancelled():
        # 客户端已经走了：查询那几次都被拦住了（不花钱），但报告这次调用会真发出去。
        # 本仓库对"客户端走了就别接着烧钱"是写死的纪律（loop.py / query_metric.py 都有），
        # 这里也不能漏。
        outcome.notices.append("客户端已断开，本次没有生成分析报告")
        emit("attribution", "客户端已断开，跳过报告生成")
    elif llm is not None and model:
        try:
            report = llm.complete(
                SYSTEM,
                # 有对照期和没有对照期是**两套格式**：没有对照期还套着"本期/对照期/
                # 变化/贡献度"四列，模型只能每格填「算不了」，用户拿到一份
                # 看起来像结果、实际全无信息的东西
                (PROMPT if has_baseline else PROMPT_NO_BASELINE).format(
                    question=question,
                    metric=card.metric,
                    definition=card.definition,
                    current_label=current_label,
                    baseline_label=baseline_label,
                    material=material,
                ),
                model=model,
                # 比普通解读宽松得多：一张卡片最多 7 个可拆维度，每个维度一张表，
                # 按 800 那种额度写一半就断了，而**截断在这一层是看不见的**
                # （客户端只返回文本，没有 finish_reason）——写半份报告比不写更误导。
                max_tokens=4000,
            ).strip()
        except Exception as e:  # noqa: BLE001 报告写不出来不该把查到的数也丢掉
            # 带上异常类型：`str(e)` 对 KeyError 只有一个 `'指标'`，排障时根本看不出
            # 是模板占位符的问题还是模型的问题（prompt 里写示范性的花括号就会这样）
            logger.warning("归因报告生成失败，降级为只给数据：%s", e)
            outcome.notices.append(
                f"报告生成失败（{type(e).__name__}: {str(e)[:120]}），下面是查到的数据"
            )
    if not report:
        report = "（本次没能生成分析报告，以下是查到的数据）\n\n" + material
        emit("attribution", "报告生成失败，已降级为只给数据")

    # 说明块用 markdown 列表写（前端会渲染成列表）；以前那种"· xxx"的行
    # 在渲染器眼里是普通段落，几行会糊成一坨
    notices = "\n".join(f"- {item}" for item in outcome.notices)
    scope = (
        f"{current_label} 对比 {baseline_label}"
        if has_baseline
        else f"{current_label}（**没取到对照期**，本次只给构成）"
    )
    message = f"{report}\n\n---\n\n**分析范围**：{scope}"
    if notices:
        message += f"\n\n**说明**\n\n{notices}"
    outcome.message = message
    return outcome
