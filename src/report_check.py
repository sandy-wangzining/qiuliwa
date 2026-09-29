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


def _matches(value: float, allowed: Iterable[float]) -> bool:
    for candidate in allowed:
        base = max(abs(value), abs(candidate))
        if base == 0:
            return True
        if abs(value - candidate) / base <= _TOLERANCE:
            return True
    return False


def unverified_numbers(report: str, allowed_values: Iterable[float]) -> list[str]:
    """报告里**在本次查询结果里找不到出处**的数字（原文），去重保序。

    返回空列表有两种情况，都要区别对待：
      - 报告里的数字全都能对上 → 好事；
      - 一次数都没取到（`allowed_values` 为空）→ 没有"允许集合"可言，
        这时报出来的等于全是误报，所以直接返回空。
    """
    allowed = [float(value) for value in allowed_values or []]
    if not allowed:
        return []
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
    """`unverified_numbers` + `number_caveat` 的便捷入口。没有可疑的就返回空串。"""
    return number_caveat(unverified_numbers(report, allowed_values))
