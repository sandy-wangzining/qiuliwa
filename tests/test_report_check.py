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
