"""归因：把"这是多少"变成"为什么会这样"。

**照思语的做法做**（`reference/siyu/`，核实过源码）：

1. **报告结构是固定模板**，写在提示词里（思语 `01-skills/data-insight/SKILL.md`
   的「输出格式规范（必须严格遵守）」是五段式，这里逐字沿用它的骨架）。
2. **拿数据的方式是受治理的**：思语只能调 `get_dashboard_names` / `get_dashboard_data`；
   qiuliwa 对应的是卡片 + 十二类护栏，每次查询都过一遍。
3. **对比哪两期由模型自己定**——这是关键。思语的代码里**没有"基期/对照组"这个概念**
   （`归因/对照组/基期` 全仓搜不到），它把整段数据交给模型，模型在那一串里找拐点、
   自己挑要对比的两期（看板那个例子里挑的是 09-12 / 09-13 / 09-14 相邻三天）。
   所以这里**只给序列、不给结论性的对比窗口**：用户问"今年这几个月怎么回事"，
   该比 9月比8月、还是比 7月、还是看整体趋势，由模型看着数据决定。
4. **过滤条件要透明**：工具把 `executed_sql` 和一段固定提醒回给模型，模型在正文里
   把"自己加的、用户没说的过滤"告知用户（思语 `query_starrocks.py:189` 的写法）。

查询计划是 `1 + 维度数` 条，比"两期各查一遍"少一半：

    总计    ：窗口内**按时间粒度**分组 → 一条序列
    每个维度：窗口内**按 维度 × 时间粒度**分组 → 一张矩阵

模型拿到的是序列/矩阵（跟思语拿到看板数据是一回事），**不是**两个算好的窗口。

为什么不用"按天分组再跨期求和"来省查询：对 `count(distinct user_id)` 这类去重指标
是错的——按天去重再相加 ≠ 区间去重。给序列就没这个问题：模型比的是**期与期**，
不需要把多期加起来。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from src import interpret, partition
from src.llm import LLMClient
from src.models import MetricCard, QueryRecord

logger = logging.getLogger(__name__)

KIND_TOTAL = "总计"
KIND_DIMENSION = "维度拆解"

#: 思语的过滤透明度提醒（`siyu_analyst/app/services/tools/query_starrocks.py:189` 的同一条）。
#: 不自己算"多了哪个过滤"——那是模型的活；代码只负责把**真实的 SQL** 交到它手上。
FILTER_REMINDER = (
    "回复用户时，对比下面每条查询的 SQL 里 WHERE 条件与用户本轮的原始问题："
    "若 SQL 中存在用户未明确提及、而是你依据卡片口径自行添加的过滤条件，"
    "必须在回答里说明实际的数据筛选范围，别让用户以为拿到的是没有限制的全量数据。"
    "用户已经说过的条件不用重复。"
)

SYSTEM = "你是数据分析师。你只根据给出的数据说话，不补充数据以外的信息。"

# 输出格式**沿用思语 data-insight 的五段骨架**（`01-skills/data-insight/SKILL.md`
# 的「输出格式规范（必须严格遵守）」），只把它的"看板"语境换成 qiuliwa 的卡片语境。
# 下面用「」标出的是示范位置，不是要照抄的字面。
PROMPT = """写一份数据洞察报告。

【用户问题】{question}
【指标】{metric}
【口径】{definition}
【时间粒度】{grain_label}
{material}

【输出格式】（**必须严格遵守**这个结构，markdown；页面会把它渲染成标题和真表格）

## 📊 [根据用户问题填写标题]

**分析主题**：[用户问的是什么]
**数据范围**：[时间范围、筛选条件等]

---

### 一、数据概览

| 指标 | 数值 | 变化 | 评价 |
|------|------|------|------|
| 「指标」 | 「数值」 | 「+/-X%」 | 「好/中/差」 |

### 二、趋势分析

[描述数据的整体趋势，2-3句话]

#### 关键时间点
- [时间点]：[发生了什么，影响是什么]

### 三、维度拆解

#### 3.1 [维度1，如：按产品]

| 维度 | 数值 | 占比 | 变化 |
|------|------|------|------|
| 「维度值」 | 「数值」 | 「X%」 | 「+/-X%」 |

[该维度的关键发现：1-2句话]

#### 3.2 [维度2]

[同上格式]

### 四、洞察发现

💡 **关键发现**：
1. [最重要的发现]
2. [次要发现]

⚠️ **异常/风险**：
- [需要关注的异常点或风险]

### 五、建议措施

🎯 **立即行动**：
- [立即可执行的建议]

📈 **持续关注**：
- [需要持续跟踪的方向]

---

*本分析由 qiuliwa 取数助手提供*

【怎么定"变化"——这是你的判断，不是代码给的】
- 上面给的是**一条序列**（按期）和**几张矩阵**（维度 × 期），**没有替你选好对比的两期**。
- 你要自己看数据决定：哪一期值得单独说、跟哪一期比、还是整体看趋势。
  用户问"今年这几个月怎么回事"，你既可以比最后两期，也可以指出拐点在哪一期。
- **说清你比的是哪两期**（例如"9月 比 8月"），别让读者猜。
- 「变化」必须两边都是同一口径、同一长度：拿 27 天的 9 月比 31 天的 8 月时，
  **要么按同期天数截齐**（8/1~8/27），**要么在报告里写明"9月只过了 27 天"**。
  悄悄比出个跌幅、其实是日历差造成的，比不给结论更糟。

【要求】
- **数值保留两位小数**，不要输出长浮点（不要出现 0.00252801 这种）
- 表格第一行是表头，第二行是 `| --- |` 分隔行，之后每个数据行都以 | 开头
- **结论必须有上面的数据支撑。** 不要编造数据里没有的因果关系——
  「因为做了活动」「因为竞品上线」这类没有数据支撑的话不许写
- 需要算的比率（占比、变化率、贡献度）自己算；算不出来（对照期为 0、或指标本身是
  比率不能相加）就说算不了，不要硬给一个数
- 数据不足以下结论时，直接说「数据不足以判断」，并说明缺什么
- 用户问的原因如果这些数据答不了，如实说清答不了，不要换个能答的问题糊弄过去
- 只输出报告正文，不要额外的解释"""


@dataclass(frozen=True)
class QueryRequest:
    """一次归因查询要查什么。调用方负责把它翻成 SQL（含分区、粒度、实体过滤、护栏）。"""

    kind: str
    content: str  # 给用户看的一句话：指标 · 范围 [· 按什么拆]
    dimension: str | None = None  # None = 不拆维度（总计序列）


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
    #: 结果被截断（顶到行数上限，或模型自己写了 LIMIT）。序列被截断最危险：
    #: 少了几期，趋势就看错了，而模型多半会把缺的那段当成"变化不大"。
    truncated: bool = False


@dataclass
class Outcome:
    """归因的产物。message 是给用户看的回答（模型写的报告，或降级后的数据）。"""

    ok: bool = True
    message: str = ""
    records: list[QueryRecord] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def _format(value: Any) -> str:
    return interpret.format_number(value)


def render_rows(
    query: PeriodQuery,
    text_columns: set[str] | None = None,
    *,
    grain: str = "",
    grain_column: str = "",
    p_start: str = "",
    p_end: str = "",
) -> str:
    """把结果渲染成 markdown 表格给模型看——思语那边模型拿到的也是这样的行数据。

    **数字先格式化**：直接给原始浮点的话，模型会照抄成 `479.23859999999996`
    写进报告，而页面上「表里没有浮点尾巴」是一条既有断言，读起来也不像人写的。

    `text_columns` 是**不能按数字格式化**的列（期、维度值）：分区号 `20260924`
    被加上千分位就成了 `20,260,924`，那是错的——前端 `fmtCell` 专门防的也是这件事。
    **比对前两边都小写**：模型写 ``AS STAT_DATE`` 会被"分组列在不在"的判定放行
    （那边两边都小写了），到这里却匹配不上白名单、于是又被格式化。

    给了 `grain` 与窗口时，**再补一列"天数"**：按期分组的首尾两桶常常不完整
    （60 天窗口按周分，第一桶 3 天、最后一桶 5 天），拿 5 天比 7 天算出来的
    "跌了三成"全是日历造成的。材料里不写天数，模型无从知道。
    """
    if not query.rows:
        return "（没有数据）"
    keep = {name.lower() for name in (text_columns or set())}
    columns = [str(c) for c in query.columns]
    with_days = bool(grain and grain_column and p_start and p_end)
    index_of_grain = next(
        (i for i, c in enumerate(columns) if c.lower() == grain_column.lower()), -1
    )
    header = list(columns) + (["天数"] if with_days else [])
    lines = [" | ".join(header)]
    lines.append(" | ".join("---" for _ in header))
    for row in query.rows:
        cells = []
        for index, value in enumerate(row):
            name = columns[index] if index < len(columns) else ""
            if value is None:
                # 空的写"（空）"而不是留白：留白会被读成 0（比率的分母为 0 时整列都是 null，
                # 那是"没有值"，不是"0%"）
                cells.append("（空）")
            elif name.lower() in keep:
                cells.append(str(value))
            else:
                cells.append(_format(value))
        if with_days:
            days = _bucket_days(grain, row[index_of_grain] if index_of_grain >= 0 else "", p_start, p_end)
            cells.append(str(days) if days is not None else "?")
        lines.append(" | ".join(cells))
    return "\n".join(lines)


def _bucket_days(grain: str, label: object, p_start: str, p_end: str) -> int | None:
    """这一桶落在统计窗口内几天（整桶就是粒度本身的长度）。算不出来返回 None。"""
    bounds = partition.bucket_bounds(grain, label)
    if bounds is None:
        return None
    start = date(int(p_start[:4]), int(p_start[4:6]), int(p_start[6:8]))
    end = date(int(p_end[:4]), int(p_end[4:6]), int(p_end[6:8]))
    first = max(bounds[0], start)
    last = min(bounds[1], end)
    if last < first:
        return None
    return (last - first).days + 1


def build_material(
    *,
    card: MetricCard,
    window_label: str,
    grain: str,
    grain_label: str,
    grain_column: str,
    p_start: str,
    p_end: str,
    total: PeriodQuery,
    breakdown: list[tuple[str, str, PeriodQuery]],
    queries: list[QueryRecord] | None = None,
) -> str:
    """把查到的数整理成给模型看的材料。

    **给的是序列，不是结论**：一条按期分的总计序列 + 每个维度一张"维度 × 期"矩阵。
    "该比哪两期"留给模型——思语的代码里根本没有基期这个概念，它就是这么做的。
    """
    lines = [f"【统计范围】{window_label}（按{grain_label}）", ""]
    lines.append("【总计序列】")
    lines.append(
        render_rows(
            total,
            {grain_column},
            grain=grain,
            grain_column=grain_column,
            p_start=p_start,
            p_end=p_end,
        )
    )
    if total.truncated:
        # 序列被截断比维度被截断更危险：少了几期，趋势直接看错，
        # 而剩下的那几期本身都是真数，模型没有任何理由怀疑。
        lines.append("（**上面的序列不完整**——结果被截断了，别据此判断趋势）")
    lines.append("")
    for name, label, query in breakdown:
        title = f"按 {label}（{name}）" if label != name else f"按 {name}"
        lines.append(f"【{title}】（{label} × 期）")
        lines.append(
            render_rows(
                query,
                {grain_column, name},
                grain=grain,
                grain_column=grain_column,
                p_start=p_start,
                p_end=p_end,
            )
        )
        if query.truncated:
            lines.append("（**上面不是全部取值**——结果被截断了，别据此说「其余可忽略」）")
        lines.append("")
    if queries:
        # 把"跑了哪些查询、各自的 SQL 是什么"一并给模型：它要据此判断
        # 有没有自己加的过滤条件（思语的做法），也要在报告里交代数据来源。
        lines.append("【本次执行的查询】（下面每条都附了真实 SQL）")
        for record in queries:
            mark = "" if record.ok else f"（**没成功**：{record.error or '原因不明'}）"
            note_text = f"｜影响：{record.impact}" if record.impact else ""
            lines.append(f"· {record.kind} | {record.content}{mark}{note_text}")
            if record.sql:
                lines.append(f"  SQL: {record.sql}")
        lines.append("")
    lines.append(f"【过滤条件透明性】{FILTER_REMINDER}")
    return "\n".join(lines).rstrip()


def run(
    *,
    question: str,
    card: MetricCard,
    entity_filters: dict[str, str],
    window_label: str,
    grain: str,
    grain_label: str,
    grain_column: str,
    p_start: str,
    p_end: str,
    run_query: Callable[[QueryRequest], PeriodQuery],
    llm: LLMClient | None = None,
    model: str = "",
    max_queries: int = 20,
    deadline_seconds: float = 180.0,
    note: Callable[[str, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
    extra_notices: list[str] | None = None,
) -> Outcome:
    """跑一次归因。`run_query` 由调用方提供（它才知道分区、粒度、实体过滤、护栏怎么接）。

    预算到点或客户端断开时**停止发起新查询**，用已经拿到的数出结论——
    半份归因比一句"失败了"有用，但必须写清只查到了哪里。
    """
    emit = note or (lambda step, message: None)
    is_cancelled = cancelled or (lambda: False)
    started = clock()
    outcome = Outcome(notices=list(extra_notices or []))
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

    # ---- 可拆的维度：只能来自卡片声明（照思语的 group_by_columns 白名单）----
    pinned = [c for c in card.entity_columns if c.name in entity_filters]
    if pinned:
        outcome.notices.append(
            "按 " + "、".join(c.name for c in pinned) + " 的拆解已跳过"
            "（你已经在问题里限定了这一项，再按它拆只会得到一行）"
        )
    plan = [
        (c.name, _short_label(c.desc, c.name))
        for c in card.entity_columns
        if c.name not in entity_filters
    ]
    if not plan:
        # 调用方本来就会拦住这种情况（见 `_run_impl`），这里只是不让它悄悄产出空报告。
        return Outcome(
            ok=False,
            message=(
                f"「{card.qualified}」没有声明可拆的维度，归因做不了。"
                f"要按产品 / 渠道拆的话，需要先在 knowledge/metrics 里"
                f"给这张卡片加 entity_columns"
            ),
        )

    emit("attribution", f"归因查询：{window_label}，按{grain_label}看序列")

    # ---- 总计序列 ----
    total = fire(
        QueryRequest(kind=KIND_TOTAL, content=f"{card.metric} · {window_label}")
    )
    if total is None or not total.ok:
        reason = (total.error if total is not None else skip_reason) or "本次没能取到"
        return Outcome(
            ok=False,
            message=f"总量序列没取到，归因做不了。原因：{reason}",
            records=outcome.records,
            notices=outcome.notices,
        )
    if not total.rows:
        return Outcome(
            ok=False,
            message=f"{window_label} 这个区间里没有数据，归因做不了。",
            records=outcome.records,
            notices=outcome.notices,
        )

    # ---- 逐维度的矩阵 ----
    breakdown: list[tuple[str, str, PeriodQuery]] = []
    for name, label in plan:
        query = fire(
            QueryRequest(
                kind=KIND_DIMENSION,
                content=f"{card.metric} · 按{label} · {window_label}",
                dimension=name,
            )
        )
        if query is None or not query.ok or not query.rows:
            reason = (query.error if query is not None else skip_reason) or "没查到数据"
            outcome.notices.append(f"按 {label} 的拆解没取到（{reason}）")
            continue
        breakdown.append((name, label, query))

    if skip_reason:
        got = len(breakdown)
        outcome.notices.append(
            f"因{skip_reason}，{len(plan)} 个维度里只拆到了 {got} 个"
        )
    emit("attribution", f"归因查询完成，共 {len(outcome.records)} 次")

    material = build_material(
        card=card,
        window_label=window_label,
        grain=grain,
        grain_label=grain_label,
        grain_column=grain_column,
        p_start=p_start,
        p_end=p_end,
        total=total,
        breakdown=breakdown,
        queries=outcome.records,
    )

    # ---- 报告由模型写（照思语）；写不出来时数不能丢 ----
    report = ""
    if is_cancelled():
        # 客户端已经走了：查询那几次都被拦住了（不花钱），但报告这次调用会真发出去。
        outcome.notices.append("客户端已断开，本次没有生成分析报告")
        emit("attribution", "客户端已断开，跳过报告生成")
    elif llm is not None and model:
        try:
            report = llm.complete(
                SYSTEM,
                PROMPT.format(
                    question=question,
                    metric=card.metric,
                    definition=card.definition,
                    grain_label=grain_label,
                    material=material,
                ),
                model=model,
                # 比普通解读宽松得多：五段结构 + 维度矩阵，按 800 那种额度写一半就断了，
                # 而**截断在这一层是看不见的**（客户端只返回文本，没有 finish_reason）
                max_tokens=4000,
            ).strip()
        except Exception as e:  # noqa: BLE001 报告写不出来不该把查到的数也丢掉
            # 带上异常类型：`str(e)` 对 KeyError 只有一个 `'指标'`，排障时看不出
            # 是模板占位符的问题还是模型的问题
            logger.warning("归因报告生成失败，降级为只给数据：%s", e)
            outcome.notices.append(
                f"报告生成失败（{type(e).__name__}: {str(e)[:120]}），下面是查到的数据"
            )
    if not report:
        report = "（本次没能生成分析报告，以下是查到的数据）\n\n" + material
        emit("attribution", "报告生成失败，已降级为只给数据")

    notices = "\n".join(f"- {item}" for item in outcome.notices)
    message = f"{report}\n\n---\n\n**统计范围**：{window_label}（按{grain_label}）"
    if notices:
        message += f"\n\n**说明**\n\n{notices}"
    outcome.message = message
    return outcome


def _short_label(desc: str, name: str) -> str:
    """维度的小标题。

    卡片的 `desc` 是写给模型看的**完整说明**（"通话类型：VIDEO_CALL 真人视频，
    MOCK_VIDEO 模拟或数字人"这种），整段拿来当标题会糊成一片、表头也放不下。
    取它开头的短名（冒号/括号之前那截），取不到就退回列名。
    """
    head = desc.strip().split("：")[0].split("(")[0].split("（")[0].strip()
    return head or name
