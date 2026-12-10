"""归因报告的**数字核对**：模型写的那段报告，数字有没有出处。

## 为什么需要这一层

普通取数路径上有一条铁律——**数字由代码写、模型只写叙述**（`interpret.build_headline`）。
归因那条路是反过来的：工具回数据，报告连同数字都由模型写。这是明确选的形态
（照思语的契约），代价也明确：**模型转述的数字与查出来的数是否一致，代码不保证**。

用户读得最认真的恰恰是这份多段报告，它却成了全系统唯一数字不保真的产物。
所以这里补一个**廉价、确定性、不阻断交付**的兜底：把"允许出现的数值集合"摆出来，
扫报告里的数字，对不上的在报告末尾如实说一句。

## 判据为什么必须保守

这一层的价值在于**报了就是真的**：假警报会让用户忽略整行提示，那时它比不存在更糟。
所以只核对满足下面两条的数字：

1. **量级 ≥ 1000**。低于它的多半是天数、期数、排名、条数——那些值在材料里也有
   （每一期都标了它覆盖几天），按"必须在结果集里能找到"去核会大量误报。
2. **不是百分比、不带万/亿这种单位后缀**。`+12.3%`、`少了 3.2 万` 都是模型算出来的
   派生量，本来就不该在原始结果里逐字出现。

换句话说：**只抓"金额被写错/编造"这一类**——它错得最隐蔽、也最贵。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from src import interpret

#: 只核对这个绝对值以上的数字（美元金额、人次这些）。见模块文档的"判据为什么必须保守"。
_MIN_CHECKED_ABS = 1000.0

#: 相对误差容差。模型把 `96819.16` 写成 `9.68 万`（96800）误差 0.02%，属于正常四舍五入；
#: 写成 `11 万` 误差 13.6%，必须报出来。
_TOLERANCE = 0.005

#: 报告里**合法的派生量**：把各期加总（×k）或折算到日均（÷k）。
#: 上限取 7 而不是更大：材料里给的是"每一期一行"的序列，最常见的一段就是一周，
#: 所以 ×2..×7 / ÷2..÷7 覆盖了现实里的合计与日均。**故意不含 10**——
#: "把 96819 写成 11 万"这类数量级错报正是要抓的目标，放它过去等于不设防。
_MAX_MULTIPLE = 7

#: 连续窗口求和/求均值的最大长度。同样取 7：材料是一周一期给出来的，
#: 比一周更长的"一段"在现实报告里基本不出现；上界小一点，允许集合也不会膨胀到
#: 什么数都能撞上（那会让这一层彻底失去意义）。
_MAX_WINDOW = 7

# 数字 token：允许千分位逗号与负号。两侧不能紧邻字母/数字/点，免得从 `v2.3.4` 里抠出数字。
_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?![\w.])")
# 紧跟这些后缀的数字是**派生量**，不是原始查询值：百分比、带单位的数量级写法。
_DERIVED_SUFFIX = re.compile(r"\s*(?:%|％|万|亿|千|百万|个百分点)")
# 年份与分区日期也不是"结果值"：报告里「2026年9月」「统计到 20260925」出现得极频繁，
# 把它们当可疑值会天天误报——而假警报会让整行提示彻底失效。
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_PARTITION_DATE = re.compile(r"^(?:19|20)\d{6}$")


def numeric_values(result: Any) -> list[float]:
    """结果集里所有数值单元格（`Decimal` / numpy 标量都算），转成 float。

    判"是不是数值"用 `interpret.is_number`——那条判据已经处理了 `Decimal`
    （MaxCompute 的 DECIMAL 列经 pandas 过来就是它）和 numpy 的 int64/float64。

    **不在主链路上**：`loop` 收尾时用的是 `allowed_values`——它除原始单元格外
    还要算上"在这张表上做的合法聚合"（窗口累计、合计…），只喂这个函数的话
    模型正常的加总会被报成可疑。留着它是因为它是最直观的那份"结果集里的数"。
    """
    values: list[float] = []
    for row in getattr(result, "rows", []) or []:
        for cell in row:
            if interpret.is_number(cell):
                try:
                    values.append(float(cell))
                except (TypeError, ValueError):  # 超大数转 float 溢出等，忽略这一个
                    continue
    return values


def _numeric(value: Any) -> float | None:
    if not interpret.is_number(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _series_from(rows: list[list[Any]], measure_index: int) -> list[list[float]]:
    """把一张结果表拆成若干条"序列"。

    序列 = 按**任意一个非度量列**分组后、组内按行序的度量值；再加度量列本身的整列。
    不区分"哪列是期、哪列是维度"是有意的：模型在报告里做的加总既可能沿期、
    也可能沿维度（"7 天累计" vs "haven 全周期合计"），两种都得算进允许集合。
    """
    series: list[list[float]] = []
    if not rows or measure_index < 0:
        return series
    # 三处下标都要护住：行可能不是等宽的（脏数据、外部构造的 slices），
    # 而这一层跑在**归因报告收尾处**——一个 IndexError 会把整轮报告打掉。
    whole = [
        value
        for row in rows
        if measure_index < len(row)
        and (value := _numeric(row[measure_index])) is not None
    ]
    if whole:
        series.append(whole)
    width = len(rows[0])
    for column in range(width):
        if column == measure_index:
            continue
        groups: dict[str, list[float]] = {}
        for row in rows:
            value = _numeric(row[measure_index]) if measure_index < len(row) else None
            if value is None:
                continue
            groups.setdefault(str(row[column]) if column < len(row) else "", []).append(value)
        series.extend(groups.values())
    return series


def allowed_values(
    slices: Iterable[dict[str, Any]], *, max_window: int = _MAX_WINDOW
) -> list[float]:
    """报告里**可以合法出现**的数值集合。比只收原始单元格宽一档。

    两类来源：

    1. **原始单元格值**——"查到的数"；
    2. **在这张结果表上做的合法聚合**——按某一列分组的组内连续若干行的和与均值。
       "4 天合计 19,599.58""7 天累计 21,768.90""日均 4,899.90""某产品全周期合计"
       全是这一类，**实测占了误报的绝大部分**（一次报告里 6 个数字被判可疑，
       逐个看全是模型合法算出来的）。不认它们，提示就变成了噪音——而噪音会让
       整行提示彻底失效，那一列的价值就在于报了就是真的。

    代价说清楚：**恰好等于某段窗口和的编造值会漏过**。这是有意的取舍——
    宁可漏掉极少数巧合，也不能让提示失去可信度。真正要抓的（数量级写错、
    数字抄反、凭印象编一个大数）都不落在这个集合里。
    """
    out: list[float] = []
    for item in slices or []:
        rows = item.get("rows") or []
        measure_index = int(item.get("measure_index", -1))
        out.extend(numeric_values_from_rows(rows))
        for series in _series_from(rows, measure_index):
            count = len(series)
            for start in range(count):
                total = 0.0
                for end in range(start, min(start + max_window, count)):
                    total += series[end]
                    out.append(total)
                    out.append(total / (end - start + 1))
            if count > max_window:
                # 整段合计与整段日均（窗口上限之外的那两种也最常见）
                whole = sum(series)
                out.append(whole)
                out.append(whole / count)
    return out


def numeric_values_from_rows(rows: list[list[Any]]) -> list[float]:
    """整张表的原始数值单元格。"""
    out: list[float] = []
    for row in rows or []:
        for cell in row:
            value = _numeric(cell)
            if value is not None:
                out.append(value)
    return out


def _candidates(report: str) -> list[str]:
    """报告里**值得核对**的数字原文（已排除派生量与小量级）。"""
    found: list[str] = []
    for match in _NUMBER.finditer(report or ""):
        if _DERIVED_SUFFIX.match(report, match.end()):
            continue
        raw = match.group(0)
        if _YEAR.match(raw) or _PARTITION_DATE.match(raw):
            continue
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        if abs(value) < _MIN_CHECKED_ABS:
            continue
        found.append(raw)
    return found


def _matches(value: float, allowed: list[float]) -> bool:
    """`value` 能不能在允许集合里找到出处（含合法的派生量）。

    **已知的性能边界**：`allowed` 在归因轮可以到**百万级**（12 片 × 1 万行的每个
    单元格，外加它们所有窗口的累加与日均），而这里对**每个候选数字**都要扫一遍
    整个集合（再乘 14 个派生量）。实测：12 片 × 200 行 ≈ 1.1 秒，× 1 万行 ≈ 2.2 秒。
    它跑在**报告收尾处**——数据早到手、用户正等着报告。

    为什么先不动它：这一列的全部价值在于「**报了就是真的**」（误报会让整行提示
    彻底失效）。把查找换成量化桶或二分，都会改变那 0.5% 相对容差的语义——
    拿判据的准确性去换 1 秒，不划算。真要优化，方向是**缩小允许集合的规模**
    （比如每片只取有代表性的行），但那是引入漏报的**产品取舍**，不是优化。
    """
    for candidate in allowed:
        base = max(abs(value), abs(candidate))
        if base == 0:
            return True
        if abs(value - candidate) / base <= _TOLERANCE:
            return True
        # 派生量：各期加总 / 折算日均。不认这两类的话，凡是"4 天合计 19,599.58"
        # "日均 4,899.90"都会被报成可疑——**实测一次报告里 6 个数被误报**，
        # 而误报会让整行提示彻底失效（那一列的价值就在于报了就是真的）。
        for k in range(2, _MAX_MULTIPLE + 1):
            for derived in (candidate * k, candidate / k):
                span = max(abs(value), abs(derived))
                if span and abs(value - derived) / span <= _TOLERANCE:
                    return True
    return False


def unverified_numbers(report: str, allowed_values: Iterable[float]) -> list[str]:
    """报告里**在本次查询结果里找不到出处**的数字（原文），去重保序。

    返回空列表有三种情况，都要区别对待：
      - 报告里的数字全都能对上（含合法的合计/日均）→ 好事；
      - 一次数都没取到（`allowed_values` 为空）→ 没有"允许集合"可言，
        这时报出来的等于全是误报，所以直接返回空；
      - 报告压根没写数字。
    """
    allowed = [float(value) for value in allowed_values or []]
    if not allowed:
        return []
    # 全量合计与日均一并算进"允许集合"——那是模型最常写、也最合法的两个派生量。
    allowed = [*allowed, sum(allowed), sum(allowed) / len(allowed)]
    suspicious: list[str] = []
    for raw in _candidates(report):
        value = float(raw.replace(",", ""))
        if _matches(value, allowed):
            continue
        if raw not in suspicious:
            suspicious.append(raw)
    return suspicious


def number_caveat(suspicious: list[str]) -> str:
    """把可疑数字渲染成一段**可直接追加到报告末尾**的话（非阻断）。"""
    if not suspicious:
        return ""
    shown = "、".join(suspicious[:8])
    more = f"（共 {len(suspicious)} 个）" if len(suspicious) > 8 else ""
    return (
        f"> ⚠️ 上面这几个数字没在本次查询的结果里找到对应值：{shown}{more}。\n"
        f"> 它们可能是模型自己算出来的（环比、占比、差额之类），也可能转述有误。\n"
        f"> 请以页面上的**「归因查询的 SQL」**和原始序列为准，不要直接采用未经核对的那几个。"
    )


def check_report_numbers(report: str, allowed_values: Iterable[float]) -> str:
    """`unverified_numbers` + `number_caveat` 的便捷入口。没有可疑的就返回空串。

    **不在主链路上**：`loop` 收尾时分开调那两个函数——它还要把 `health_caveat`
    的结果拼在同一个提示里，包成一体会拿不到中间值。别拿这里当"校验接在哪"的入口。
    """
    return number_caveat(unverified_numbers(report, allowed_values))


#: 五段式报告的必需小节（模板见 `attribution.REPORT_SPEC`）。
_SECTIONS = ("数据概览", "趋势分析", "维度拆解", "洞察", "建议")


def report_health(
    report: str,
    *,
    queried_dimensions: list[list[str]],
    menu_dimensions: list[str],
) -> list[str]:
    """归因报告的**结构体检**：报告里有没有"没有依据的那一节"。

    返回一串问题描述（空列表 = 没发现问题）。全部是**非阻断**提示：报告照给，
    缺哪块如实说——而不是替用户圆一份看起来完整的分析。

    两条判据都用现成事实直接判定，不需要理解报告语义：

    1. 报告写了「维度拆解」，而本轮**一个维度切片都没查**——那一节里的数字没有出处
       （本轮的材料只给了总计序列）。提示词和「还没查」账本都在拦这件事，
       但那是软约束，实测模型会一条维度都不查就写"当前数据无法完成维度拆解"。
    2. 五段式**基本没照模板写**（缺 3 节及以上）——说明这一轮输出跑偏或被截断了。

    判据刻意偏松（第 2 条要缺 3 节才报）：体检报告本身变成噪音就没人看了。
    """
    text = report or ""
    issues: list[str] = []
    queried = {dim for dimensions in (queried_dimensions or []) for dim in dimensions}
    aliases = {
        "平台": ("平台", "platform"), "产品": ("产品", "app_name", "应用"),
        "渠道": ("渠道", "channel"), "新老用户": ("新老用户", "is_new_user"),
        "支付来源": ("支付来源", "pay_source"), "商品类型": ("商品类型", "product_type"),
    }
    for dimension in {*menu_dimensions, *queried}:
        if dimension not in queried:
            continue
        names = aliases.get(dimension, (dimension,))
        for name in names:
            if re.search(
                rf"(?:无法|不能|不支持|没法)[^。；;\n]{{0,12}}?(?:按\s*)?{re.escape(name)}"
                rf"|{re.escape(name)}[^。；;\n]{{0,12}}?(?:无法|不能|不支持|没法)"
                rf"[^。；;\n]{{0,8}}?(?:拆|取数|分组)",
                text,
            ):
                issues.append(
                    f"报告说「{dimension}」不能拆/取数，但本轮实际查过按 {dimension} 的切片；"
                    f"请核对这一节的结论。"
                )
                break
    if "维度拆解" in text and not any(queried_dimensions or []):
        scope = "、".join(menu_dimensions) if menu_dimensions else "（卡片没声明可拆维度）"
        issues.append(
            f"报告里有「维度拆解」这一节，但本轮**一个维度切片都没查**——"
            f"那一节的数字没有出处（本轮只查了总计序列）。"
            f"这张卡片能拆的是：{scope}"
        )
    missing = [name for name in _SECTIONS if name not in text]
    if len(missing) >= 3:
        issues.append(
            f"报告结构不完整：缺了 {'、'.join(missing)} 这些小节"
            f"（五段式模板在系统提示词里）——可能是输出被截断，或者模型没按模板写"
        )
    return issues


def health_caveat(issues: list[str]) -> str:
    """把体检结论渲染成一段**可直接追加到报告末尾**的话（非阻断）。"""
    if not issues:
        return ""
    lines = "\n".join(f"> - {issue}" for issue in issues)
    return (
        f"> ⚠️ 下面这 {len(issues)} 处需要你自己确认（**不影响上面内容的交付**）：\n"
        f"{lines}\n"
        "> 数字与口径请以页面上的「归因查询的 SQL」和原始序列为准。"
    )
