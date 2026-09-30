"""归因：把"这是多少"变成"为什么会这样"。

**照思语的做法做**（`reference/siyu/`，核实过源码）：

1. **工具回数据，模型决定还查什么、最后写报告。** 思语的取数工具（`query_starrocks` /
   `get_dashboard_data`）返回的就是行数据；"跟哪一期比、还要拆哪个维度"由模型在 agent
   循环里自己定——它代码里**没有"基期/对照组"这个概念**（`对照组/基期/贡献度`
   在六个仓里 0 命中）。所以这里每次调用**只跑模型问的那一个切片**，
   再把"这张卡片还能按什么拆"一并交回去（对应思语先 `get_dashboard_names` 拿看板列表）。
2. **报告结构是固定模板**，写在给模型的话里（思语 `01-skills/data-insight/SKILL.md`
   的「输出格式规范（必须严格遵守）」是五段式，这里逐字沿用它的骨架）。
3. **过滤条件要透明**：把这次的真实 SQL 和一段提醒一起交回去，由模型在报告里
   把"自己加的、用户没说的过滤"告知用户（思语 `query_starrocks.py:189` 的写法）。

**每期都标天数**：按期分组的首尾两桶常常不完整（60 天窗口按周分，第一桶 3 天、
最后一桶 5 天），拿 5 天比 7 天算出来的"跌了三成"全是日历造成的。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from src import interpret, partition
from src.models import MetricCard

#: 思语的过滤透明度提醒（`siyu_analyst/app/services/tools/query_starrocks.py:189` 的同一条）。
#: 不自己算"多了哪个过滤"——那是模型的活；代码只负责把**真实的 SQL** 交到它手上。
FILTER_REMINDER = (
    "回复用户时，对比上面 SQL 里 WHERE 条件与用户本轮的原始问题："
    "若 SQL 中存在用户未明确提及、而是你依据卡片口径自行添加的过滤条件，"
    "必须在回答里说明实际的数据筛选范围，别让用户以为拿到的是没有限制的全量数据。"
    "用户已经说过的条件不用重复。"
)

# 报告格式**逐字沿用思语 data-insight 的五段骨架**（`01-skills/data-insight/SKILL.md:53`
# 的「输出格式规范（必须严格遵守）」），只把它的"看板"语境换成 qiuliwa 的卡片语境。
# 下面用「」标出的是示范位置，不是要照抄的字面。
#
# **它属于系统提示词，不属于工具结果**——这是思语的做法：格式要么在
# `data_insight/prompt.py:33`「## 输出格式（Markdown）」里、要么在 skill 正文里，
# 两处都在**这一轮的开头**给模型，思语从不把它追加在某次取数的返回值后面。
# 挂在工具结果上有个要命的副作用：那份"材料"看着就像一份写好的报告，
# 一旦被当成回答交出去（真出过这个 bug），用户看到的就是满屏模板占位符。
REPORT_SPEC = """## 输出格式规范（必须严格遵守）

页面会把下面的 markdown 渲染成标题和真表格，照这个结构写：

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

⚠️ **异常/风险**：
- [需要关注的异常点或风险]

### 五、建议措施

🎯 **立即行动**：
- [立即可执行的建议]

📈 **持续关注**：
- [需要持续跟踪的方向]

---

*本分析由 qiuliwa 取数助手提供*

### 几条要求

- **比哪两期由你定。** 工具给的是序列，没有替你选好对比的两期——你要自己看数据决定
  哪一期值得单独说、跟哪一期比、还是整体看趋势，并在报告里**说清你比的是哪两期**。
- **注意每期的天数。** 材料里每一期都标了它落在统计窗口里几天。拿 5 天比 7 天时，
  要么按日均比、要么在报告里写明"这一期只覆盖 5 天"——悄悄比出个跌幅、
  其实是日历差造成的，比不给结论更糟。
- **数值保留两位小数**，不要输出长浮点（不要出现 0.00252801 这种）。
- 表格第一行是表头，第二行是 `| --- |` 分隔行，之后每个数据行都以 | 开头。
- **结论必须有上面的数据支撑。** 不要编造数据里没有的因果关系——
  「因为做了活动」「因为竞品上线」这类没有数据支撑的话不许写。
- 需要算的比率（占比、变化率）自己算；算不出来（分母为 0、或指标本身是比率不能相加）
  就说算不了，不要硬给一个数。
- 数据不足以下结论时，直接说「数据不足以判断」，并说明缺什么。
- 用户问的原因如果这些数据答不了，如实说清答不了，不要换个能答的问题糊弄过去。
- **写「三、维度拆解」之前，你必须真的查过至少一个维度**（见【还没查】那一行，
  问一句「各产品名称的……」「各平台的……」就行，卡片声明的维度不需要额外确认口径）。
  一个维度都没查过就别写这一节——**更不许写「无法拆解」**：那是你没查，不是查不到。
- 只输出报告正文，不要额外的解释。"""


def _format(value: Any) -> str:
    return interpret.format_number(value)


def _bucket_days(grain: str, label: object, p_start: str, p_end: str) -> int | None:
    """这一期落在统计窗口内几天（整期就是粒度本身的长度）。算不出来返回 None。"""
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


# 贴给模型的行数上限。`interpret` 那条路只取 50 行，这里放宽得多——归因材料是模型
# 写报告的**唯一依据**，砍太狠会让报告缺依据；但也不能不封顶：结果集上限
# `row_limit` 默认 10000，一条高基数维度 × 30 天的切片能贴出几十 KB，
# 而这份材料**每轮都要重发**（归因轮往返十几次），最坏是上下文超窗、provider 直接
# 报错、整轮白跑。截断时材料里会写明"只列了前 N 行"，模型能向用户交代这个限制。
_MATERIAL_ROW_LIMIT = 500


def render_rows(
    result: Any,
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

    给了 `grain` 与窗口时**再补一列"天数"**：按期分组的首尾两桶常常不完整。
    """
    if not result.rows:
        return "（没有数据）"
    keep = {name.lower() for name in (text_columns or set())}
    columns = [str(c) for c in result.columns]
    with_days = bool(grain and grain_column and p_start and p_end)
    index_of_grain = next(
        (i for i, c in enumerate(columns) if c.lower() == grain_column.lower()), -1
    )
    header = list(columns) + (["天数"] if with_days else [])
    lines = [" | ".join(header)]
    lines.append(" | ".join("---" for _ in header))
    body_rows = list(result.rows)
    truncated_note = ""
    if len(body_rows) > _MATERIAL_ROW_LIMIT:
        truncated_note = (
            f"\n\n（上面只列了前 {_MATERIAL_ROW_LIMIT} 行，这次查询实际返回 {len(body_rows)} 行。"
            f"要看清其中某一段，换一个更窄的切片再查一次）"
        )
        body_rows = body_rows[:_MATERIAL_ROW_LIMIT]
    for row in body_rows:
        cells = []
        for index, value in enumerate(row):
            name = columns[index] if index < len(columns) else ""
            if value is None:
                # 空的写"（空）"而不是留白：留白会被读成 0（比率的分母为 0 时整列都是
                # null，那是"没有值"，不是"0%"）
                cells.append("（空）")
            elif name.lower() in keep:
                cells.append(str(value))
            else:
                cells.append(_format(value))
        if with_days:
            label = row[index_of_grain] if index_of_grain >= 0 else ""
            days = _bucket_days(grain, label, p_start, p_end)
            cells.append(str(days) if days is not None else "?")
        lines.append(" | ".join(cells))
    return "\n".join(lines) + truncated_note


def build_material(
    *,
    card: MetricCard,
    question: str,
    window_label: str,
    grain: str,
    grain_label: str,
    grain_column: str,
    p_start: str,
    p_end: str,
    result: Any,
    dimensions: list[str],
    truncated: bool,
    sql: str,
    impact: str,
    dimension_menu: str,
    widen_note: str = "",
    queried_slices: list[list[str]] | None = None,
    menu_dims: list[str] | None = None,
) -> str:
    """这一次查询交给模型的东西：**只有数据**（+ 还能按什么拆、这次查了什么）。

    **只给这一次的切片**——前几次的结果已经在对话历史里了，重复贴会把上下文撑爆
    （思语的处理方式一样：每轮工具结果只回本次取到的数据）。

    **报告格式不在这里**：它属于系统提示词（`REPORT_SPEC`）。思语两条路都这么做——
    `data_insight/prompt.py` 把格式写在系统提示词里、`SKILL.md` 写在 skill 正文里，
    从不追加在工具返回值后面。挂在工具结果上的副作用是那份材料**看着就像一份报告**，
    一旦被当成回答交出去，用户看到的就是满屏模板占位符。
    """
    title = (
        f"【本次数据】（按 {'、'.join(dimensions)} × 期）"
        if dimensions
        else "【本次数据】（按期）"
    )
    lines = [f"【统计范围】{window_label}（按{grain_label}）"]
    if widen_note:
        lines.append(f"（{widen_note}）")
    lines.append("")
    lines.append(title)
    lines.append(
        render_rows(
            result,
            {grain_column, *dimensions},
            grain=grain,
            grain_column=grain_column,
            p_start=p_start,
            p_end=p_end,
        )
    )
    if truncated:
        lines.append("（**上面的数不是全部**——结果被截断了，别据此判断趋势）")
    lines.append("")
    lines.append(f"【这张卡片还能按这些维度拆】{dimension_menu}")
    # **已查 / 还没查**：把事实摆出来，别指望模型自己记得查过什么。
    # 实测它会一条维度都不查就写「当前数据无法完成维度拆解」，还在报告里老老实实
    # 列出「卡片支持、但本轮尚未查询」的七个维度——它知道、但没做。
    queried = queried_slices or []
    if menu_dims is not None:
        done: set[str] = {name for slice_dims in queried for name in slice_dims}
        todo = [name for name in menu_dims if name not in done]
        done_label = "、".join(
            "、".join(slice_dims) if slice_dims else "总计序列" for slice_dims in queried
        )
        lines.append(f"【本轮已查】{done_label or '（还没有）'}")
        # 三种情况不能混成一句话：没有可拆维度 / 都查过了 / 还剩几个。
        # 「都查过了」在第一种情况下是假的（一个维度都没有，谈不上查过）。
        if not menu_dims:
            lines.append("【还没查】（这张卡片没有声明可拆的维度）")
        else:
            lines.append(f"【还没查】{'、'.join(todo) if todo else '（都查过了）'}")
    lines.append(f"【这次查的 SQL】{sql}")
    if impact and "口径过滤完整" not in impact:
        lines.append(f"【口径提示】{impact}")
    lines.append(f"【过滤条件透明性】{FILTER_REMINDER}")
    lines.append("")
    lines.append(
        "【下一步】还需要别的切片就继续调这个工具（比如「9月各产品的通话订单数」）；"
        "够了就按系统提示词里那份模板写报告。"
        "**写「维度拆解」那一节之前必须先真的查过至少一个维度**——"
        "光有总量序列说不出「为什么」。一个都没查就别写这一节，"
        "**更不许写「无法拆解」**：那是没查，不是查不到——"
        "【还没查】那行就是还能查的维度。"
    )
    return "\n".join(lines)
