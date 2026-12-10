"""归因报告的数字核对：只抓"金额被写错/编造"，不制造假警报。

归因那条路的报告**连数字都由模型写**（工具只回数据），是全系统唯一数字化不保真的
产物；而用户读得最认真的正是这一份。这一层是确定性兜底，不阻断交付。

判据刻意保守：假警报会让用户忽略整行提示，那时它比不存在更糟。
"""

from __future__ import annotations

import pytest

from src import report_check
from src.models import QueryResult


def _result(values) -> QueryResult:
    return QueryResult(
        sql="SELECT stat_date, payment_amount FROM t WHERE pt = '20260925'",
        table="t",
        partition="pt = '20260925'",
        columns=["stat_date", "payment_amount"],
        rows=[[f"2026-09-{index + 1:02d}", value] for index, value in enumerate(values)],
        row_count=len(values),
    )


def test_结果集里的数值都进账本():
    values = report_check.numeric_values(_result([96819.16, 12345]))
    assert sorted(values) == [12345.0, 96819.16]


def test_维度列不是数值不算进来():
    assert report_check.numeric_values(_result(["20260925"])) == []


def test_模型转述错了金额要被抓出来():
    """实测过的那类：SQL 查出来 96819.16，报告里复述成「11 万多」。"""
    allowed = report_check.numeric_values(_result([96819.16]))
    suspicious = report_check.unverified_numbers("本月支付金额 110000，环比下降。", allowed)
    assert suspicious == ["110000"]
    caveat = report_check.number_caveat(suspicious)
    assert "110000" in caveat
    assert "归因查询的 SQL" in caveat


def test_正常四舍五入不算错():
    allowed = report_check.numeric_values(_result([96819.16]))
    assert report_check.unverified_numbers("本月支付金额 96800，与上期基本持平。", allowed) == []
    assert report_check.unverified_numbers("本月支付金额 96,819.16。", allowed) == []


@pytest.mark.parametrize(
    "text",
    [
        "环比下降 12.3%",       # 百分比：派生量
        "增长了 1200%",         # 量级够了，但带百分号后缀 → 派生量
        "少了 1100 万",         # 带数量级单位 → 派生量
        "少了 3.2 万",
        "这一期只覆盖 5 天",      # 天数：材料里本来就有
        "排第 3 名",
        "共 12 个产品",
        "覆盖 2026 年 9 月",     # 年份不是结果值
    ],
)
def test_派生量和小数字不报(text: str):
    """假警报会让用户忽略整行提示——那一列的价值就在于报了就是真的。"""
    allowed = report_check.numeric_values(_result([96819.16]))
    assert report_check.unverified_numbers(text, allowed) == []


def test_一次数都没取到时不做核对():
    """没有"允许集合"可言时，报出来的等于全是误报，所以直接不核。"""
    assert report_check.unverified_numbers("金额 110000", []) == []
    assert report_check.check_report_numbers("金额 110000", []) == ""


def test_报告全对时一个字都不加():
    allowed = report_check.numeric_values(_result([96819.16, 50000]))
    assert report_check.check_report_numbers("本期 96819.16，上期 50000。", allowed) == ""


def test_可疑数字很多时只列前几个():
    allowed = report_check.numeric_values(_result([96819.16]))
    report = " ".join(str(1000000 + index * 7777) for index in range(12))
    suspicious = report_check.unverified_numbers(report, allowed)
    assert len(suspicious) == 12
    assert "共 12 个" in report_check.number_caveat(suspicious)


def test_重复出现的同一个数字只报一次():
    allowed = report_check.numeric_values(_result([96819.16]))
    assert report_check.unverified_numbers("110000 和 110000 都是错的", allowed) == ["110000"]


# ── 合法派生量：合计 / 日均 / 全量和 ────────────────────────────────────
#
# 这一组是**真实模型跑出来的误报**换来的：一次归因报告里 6 个数字被判可疑，
# 逐个看全是模型合法算出来的（4 天合计、日均、全量累计）。
# 误报会让整行提示彻底失效——那一列的价值就在于报了就是真的。


@pytest.mark.parametrize(
    "text",
    [
        "9/19–9/22 合计 19599.58",        # 4 天加总（≈4899.9 × 4）
        "日均通话收入 4899.90",             # 折算日均
        "近 3 天合计 14699.70",
        "7 天累计 34299.30",
    ],
)
def test_合计与日均不算可疑(text: str):
    allowed = report_check.numeric_values(_result([4899.90]))
    assert report_check.unverified_numbers(text, allowed) == [], text


def test_数量级错报仍然要抓():
    """`×2..×7` 是为了认"周内加总"，**故意不含 10**：
    "把 96819 写成 11 万"这类数量级错报正是要抓的目标。"""
    allowed = report_check.numeric_values(_result([96819.16]))
    assert report_check.unverified_numbers("本月支付金额 110000", allowed) == ["110000"]
    assert report_check.unverified_numbers("本月支付金额 968000", allowed) == ["968000"]


# ── 报告体检：有没有"没有依据的那一节" ─────────────────────────────────


_GOOD_REPORT = """
## 📊 标题
### 一、数据概览
| 指标 | 数值 |
|---|---|
| 支付金额 | 96819.16 |
### 二、趋势分析
先降后升。
### 三、维度拆解
按产品拆：haven 占比最高。
### 四、洞察发现
- 主要来自 haven。
### 五、建议措施
- 关注 haven。
"""


def test_报告写了维度拆解却一个维度都没查要报出来():
    """提示词和「还没查」账本都在拦这件事，但那是软约束。

    实测模型会一条维度都不查就写"当前数据无法完成维度拆解"。这里把它变成
    一条**如实的**末尾提示，并顺带告诉用户这张卡片能拆什么（否则只是指责）。
    """
    issues = report_check.report_health(
        _GOOD_REPORT, queried_dimensions=[[]], menu_dimensions=["app_name", "channel"]
    )
    assert len(issues) == 1
    assert "一个维度切片都没查" in issues[0]
    assert "app_name" in issues[0]
    assert "维度拆解" in report_check.health_caveat(issues)


def test_查过维度就不报():
    issues = report_check.report_health(
        _GOOD_REPORT, queried_dimensions=[[], ["app_name"]], menu_dimensions=["app_name"]
    )
    assert issues == []


def test_报告结构基本没照模板写要报出来():
    issues = report_check.report_health(
        "## 随便写了一段话\n支付金额是 96819.16，跌了。",
        queried_dimensions=[[], ["app_name"]],
        menu_dimensions=["app_name"],
    )
    assert len(issues) == 1
    assert "结构不完整" in issues[0]


def test_合规的报告一句提示都不加():
    assert report_check.report_health(
        _GOOD_REPORT, queried_dimensions=[[], ["app_name"]], menu_dimensions=["app_name"]
    ) == []
    assert report_check.health_caveat([]) == ""


# ── 合法派生量：合计 / 日均 / 全量和 ────────────────────────────────────
#
# 这一组是**真实模型跑出来的误报**换来的：一次归因报告里 6 个数字被判可疑，
# 逐个看全是模型合法算出来的（4 天合计、日均、全量累计）。
# 误报会让整行提示彻底失效——那一列的价值就在于报了就是真的。


# ── 报告体检：有没有"没有依据的那一节" ─────────────────────────────────




def test_报告声称平台不能拆但实际查过要提示():
    report = _GOOD_REPORT + "\nplatform 维度因多表口径限制无法取数。\n"
    issues = report_check.report_health(
        report, queried_dimensions=[[], ["平台"]], menu_dimensions=["平台"],
    )
    assert any("平台" in issue and "实际查过" in issue for issue in issues)
