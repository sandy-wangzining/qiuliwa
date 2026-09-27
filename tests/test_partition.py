"""时间解析与分区存在性测试。

重点是最后两条：分区没产出时必须明确失败，绝不降级成 0。
"""

from __future__ import annotations

from datetime import date

import pytest

from src.partition import (
    PartitionNotReady,
    format_partition,
    resolve_partition_or_raise,
    resolve_time,
    to_partition_literals,
)

TODAY = date(2026, 9, 24)  # 周四


class FakeChecker:
    def __init__(self, existing: set[str]) -> None:
        self.existing = existing

    def partition_exists(self, table: str, partition_key: str, value: str) -> bool:
        return value in self.existing


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("昨天", "2026-09-23"),
        ("昨日", "2026-09-23"),
        ("今天", "2026-09-24"),
        ("前天", "2026-09-22"),
        ("2026-09-20", "2026-09-20"),
        ("20260920", "2026-09-20"),
        ("9月20日", "2026-09-20"),
    ],
)
def test_single_day_expressions(expr: str, expected: str):
    assert resolve_time(expr, today=TODAY).resolved == expected


def test_last_n_days_is_a_closed_range():
    slot = resolve_time("近7天", today=TODAY)
    assert slot.is_range
    assert (slot.range_start, slot.range_end) == ("2026-09-17", "2026-09-23")


def test_last_week_is_closed_range():
    slot = resolve_time("上周", today=TODAY)
    assert (slot.range_start, slot.range_end) == ("2026-09-14", "2026-09-20")


def test_last_month_is_closed_range():
    slot = resolve_time("上月", today=TODAY)
    assert (slot.range_start, slot.range_end) == ("2026-08-01", "2026-08-31")


def test_unknown_expression_raises_instead_of_guessing():
    with pytest.raises(ValueError, match="没看懂时间"):
        resolve_time("那次大促", today=TODAY)


def test_missing_time_defaults_to_yesterday_and_says_so():
    slot = resolve_time("", today=TODAY)
    assert slot.resolved == "2026-09-23"
    assert "默认昨天" in slot.expr


def test_partition_literal_format():
    slot = resolve_time("昨天", today=TODAY)
    assert to_partition_literals(slot) == ("20260923", "20260923")
    assert format_partition(date(2026, 9, 23)) == "20260923"


def test_partition_ready_passes_through():
    checker = FakeChecker({"20260923"})
    start, end, note = resolve_partition_or_raise(
        resolve_time("昨天", today=TODAY), "omigo_dw.dws_user_login", checker
    )
    assert (start, end) == ("20260923", "20260923")
    assert note == ""


def test_partition_missing_falls_back_and_tells_user():
    """T-1 没产出时回退 T-2，并且明确告诉用户回退了。"""
    checker = FakeChecker({"20260922"})
    start, end, note = resolve_partition_or_raise(
        resolve_time("昨天", today=TODAY), "omigo_dw.dws_user_login", checker
    )
    assert (start, end) == ("20260922", "20260922")
    assert "尚未产出" in note and "20260922" in note


def test_partition_missing_raises_never_returns_zero():
    """最关键的一条：查不到就说查不到，绝不静默返回 0。"""
    checker = FakeChecker(set())
    with pytest.raises(PartitionNotReady) as exc:
        resolve_partition_or_raise(
            resolve_time("昨天", today=TODAY), "omigo_dw.dws_user_login", checker
        )
    message = str(exc.value)
    assert "没有数据" in message
    assert "这不是 0" in message
