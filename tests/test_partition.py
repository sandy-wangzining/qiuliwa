"""时间解析与分区存在性测试。

重点是最后两条：分区没产出时必须明确失败，绝不降级成 0。
"""

from __future__ import annotations

from datetime import date

import pytest

from src.datasource import FixtureDataSource
from src.partition import (
    PartitionNotReady,
    format_partition,
    normalize_time_grain,
    resolve_partition_or_raise,
    resolve_time,
    time_grain_sql,
    to_partition_literals,
)

TODAY = date(2026, 9, 24)  # 周四


# ---------------------------------------------------------------------------
# 任意区间：「X 到 Y」是最正常的取数写法，不该被"没看懂时间"挡下来
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "2026-09-01到2026-09-15",
        "从2026-09-01到2026-09-15",
        "20260901~20260915",
        "9月1日到9月15日",
        "9月1日到15日",          # 第二个端点只写"日"，沿用上一个的年月
        "2026年9月1日到2026年9月15日",
        "9月1日-9月15日",         # 减号分隔
    ],
)
def test_显式区间都认(text):
    slot = resolve_time(text, today=date(2026, 9, 27))
    assert slot.is_range
    assert (slot.range_start, slot.range_end) == ("2026-09-01", "2026-09-15"), text


def test_区间的端点可以是月或年():
    today = date(2026, 9, 27)
    slot = resolve_time("2026年1月到3月", today=today)
    assert (slot.range_start, slot.range_end) == ("2026-01-01", "2026-03-31")

    slot = resolve_time("2025年到2026年9月", today=today)
    assert (slot.range_start, slot.range_end) == ("2025-01-01", "2026-09-30")


def test_起点晚于终点要报错而不是猜():
    with pytest.raises(ValueError, match="起点晚于终点"):
        resolve_time("9月15日到9月1日", today=date(2026, 9, 27))


@pytest.mark.parametrize(
    "text,expected_start",
    [("本月", "2026-09-01"), ("今年", "2026-01-01"), ("本周", "2026-09-21")],
)
def test_未结束的周期末端截到昨天(text, expected_start):
    """数仓是 T-1。拿"今天"当末端必然查不到分区——以前的"本月/本周"就是这么写的，
    数据晚两天就直接报"数据未产出"，而它明明有数据（回退只退一天，兜不住两天滞后）。"""
    slot = resolve_time(text, today=date(2026, 9, 27))
    assert slot.range_start == expected_start
    assert slot.range_end == "2026-09-26"


# ---------------------------------------------------------------------------
# 时间粒度：按月/按年汇总是最正常的取数需求
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,grain",
    [
        ("按月汇总", "month"),
        ("月", "month"),
        ("每月", "month"),
        ("按月份", "month"),
        ("按天", "day"),
        ("按周", "week"),
        ("按季度", "quarter"),
        ("年度", "year"),
        # 五种粒度的"度"写法要对称：「年度」认得出来，「月度」也得认——
        # 少一个就会落到"卡片没声明这个维度"，而「月度」是极常见的说法
        ("月度", "month"),
        ("周度", "week"),
        # 「日报/周报/月报」在取数语境里就是指粒度
        ("日报", "day"),
        ("周报", "week"),
        ("月报", "month"),
        ("季报", "quarter"),
        ("年报", "year"),
    ],
)
def test_时间粒度认得出来(text, grain):
    assert normalize_time_grain(text) == grain


@pytest.mark.parametrize(
    "text,grain",
    [
        # 「按X」「每X」：五种粒度都要成立
        ("按日", "day"),
        ("每日", "day"),
        ("按周", "week"),
        ("每周", "week"),
        ("按月", "month"),
        ("每月", "month"),
        ("按季", "quarter"),
        ("每季", "quarter"),
        ("按年", "year"),
        ("每年", "year"),
        # 「X度」是月/季/年的常见说法（"日度""周度"不是词，不强求）
        ("月度", "month"),
        ("季度", "quarter"),
        ("年度", "year"),
        # 「X份」只有月份/年份是词
        ("月份", "month"),
        ("年份", "year"),
        # 「X报」在取数语境里就是粒度
        ("日报", "day"),
        ("周报", "week"),
        ("月报", "month"),
        ("季报", "quarter"),
        ("年报", "year"),
    ],
)
def test_粒度的各种写法都认得出来(text, grain):
    """同一种粒度的常见说法要**对称地**认得出来。

    不对称就是 bug：用户换个说法就查不出来，而报错是"卡片没声明这个维度"，
    看起来像卡片的问题，不像识别的问题——「年度」认得出、「月度」认不出就是这样。
    """
    assert normalize_time_grain(text) == grain


@pytest.mark.parametrize("text", ["按产品", "按渠道", "国家", "平台", "app_name", "产品"])
def test_业务维度不会被当成时间粒度(text):
    """认错方向的后果是"按产品拆"被当成按天分组——数字看着正常，但不是用户要的。"""
    assert normalize_time_grain(text) == ""


@pytest.mark.parametrize(
    "grain,expected",
    [
        ("day", "20260925"),
        ("week", "2026-W39"),
        ("month", "202609"),
        ("quarter", "2026-Q3"),
        ("year", "2026"),
    ],
)
def test_五种粒度的表达式在本地样例上真能跑(grain, expected):
    """别只测「表达式只碰分区列」——那验不了它到底跑不跑得起来。

    SQLite 没有 concat / to_date / weekofyear / quarter，所以 fixture 里补了这四个
    （见 FixtureDataSource）。不补的话「按周」「按季」在本地直接执行失败，
    而且那两个表达式**永远执行不到**，等于零测试覆盖——改错了要等生产上
    真有人按季度问才发现。

    期望值是 2026-09-25 的取值，和在生产库上真跑出来的一致（见 partition.py
    顶部注释记的那四个结果）。
    """
    expression, alias = time_grain_sql(grain, "pt")
    result = FixtureDataSource().execute(
        f"SELECT {expression} AS {alias} FROM dwd_social_call_di WHERE pt = '20260925' LIMIT 1"
    )
    assert str(result.iloc[0][alias]) == expected


def test_粒度表达式只碰分区列():
    """表达式只作用在分区列上，WHERE 里的分区裁剪才不会被破坏（不然就是全表扫描）。"""
    for grain in ("day", "week", "month", "quarter", "year"):
        expression, alias = time_grain_sql(grain, "pt")
        assert "pt" in expression
        assert alias.startswith("stat_")
        assert "select" not in expression.lower()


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


# ---------------------------------------------------------------------------
# 对照组（归因用）：previous_period
#
# 这里是归因里**最容易错、错了又最看不出来**的地方：拿不等长的两期去比，
# 差值里混着日历因素，而报告读起来完全正常。所以逐条钉住每个形态。
# ---------------------------------------------------------------------------


def _bounds(slot) -> tuple[str, str]:
    """单日槽位只有 resolved，区间槽位才有 range_start/range_end。"""
    if slot.is_range and slot.range_start and slot.range_end:
        return slot.range_start, slot.range_end
    return slot.resolved, slot.resolved


@pytest.mark.parametrize(
    "expr,today,expected",
    [
        # 单日 → 前一天
        ("昨天", date(2026, 9, 24), ("2026-09-22", "2026-09-22")),
        # 未结束的周期：当期被截到昨天，对照期**也按已过天数裁**。
        # 不裁的话是 8/1~8/31（31 天对 23 天），比出来的"跌幅"里混着 8 天日历差。
        ("本月", date(2026, 9, 24), ("2026-08-01", "2026-08-23")),
        # 已结束的周期：整期对整期
        ("上月", date(2026, 9, 24), ("2026-07-01", "2026-07-31")),
        ("上周", date(2026, 9, 24), ("2026-09-07", "2026-09-13")),
        # 显式区间（不对齐日历）→ 按长度等长位移
        ("2026-09-14到2026-09-16", date(2026, 9, 24), ("2026-09-11", "2026-09-13")),
        # 近 N 天 → 往前推 N 天
        ("近7天", date(2026, 9, 24), ("2026-09-10", "2026-09-16")),
    ],
)
def test_previous_period_is_equal_length(expr, today, expected):
    from src.partition import previous_period

    slot = resolve_time(expr, today=today, tz="UTC")
    prev = previous_period(slot)
    assert prev is not None
    assert _bounds(prev) == expected
    current_start, current_end = _bounds(slot)
    prev_start, prev_end = _bounds(prev)
    current_days = (date.fromisoformat(current_end) - date.fromisoformat(current_start)).days + 1
    prev_days = (date.fromisoformat(prev_end) - date.fromisoformat(prev_start)).days + 1
    assert current_days == prev_days, f"{expr}：{current_days} 天对 {prev_days} 天"


def test_对照期比当期短时如实短着_不假装等长():
    """3 月 31 天对 2 月 28 天——**这是日历事实，不是 bug**，但也**不能被瞒着**。

    2 月不可能凭空多出 3 天，所以 `previous_period` 只能给 28 天。危险的不是这个结果，
    而是"当成等长来比、什么都不说"：那样差值里那 3 天会被写成业务结论。
    代码的处置是把天数写进区间标签，并由 `attribution.run` 明确提示两期长度不同。
    """
    from src.partition import previous_period

    slot = resolve_time("上月", today=date(2026, 4, 20), tz="UTC")
    prev = previous_period(slot)
    assert prev is not None
    current_days = (
        date.fromisoformat(slot.range_end) - date.fromisoformat(slot.range_start)
    ).days + 1
    prev_days = (
        date.fromisoformat(prev.range_end) - date.fromisoformat(prev.range_start)
    ).days + 1
    assert (current_days, prev_days) == (31, 28)
    assert prev.range_start == "2026-02-01" and prev.range_end == "2026-02-28"


@pytest.mark.parametrize(
    "expr,grain,today,expected",
    [
        # 区间是"周期的容器"、粒度比它更细 → 拆出最后一期
        ("2026年", "month", date(2026, 9, 28), ("2026-09-01", "2026-09-27")),
        ("今年", "month", date(2026, 9, 28), ("2026-09-01", "2026-09-27")),
        ("本季度", "month", date(2026, 9, 28), ("2026-09-01", "2026-09-27")),
        # 粒度不比区间细 → 不拆
        ("9月", "month", date(2026, 9, 28), None),
        ("上月", "month", date(2026, 9, 28), None),
        ("昨天", "day", date(2026, 9, 28), None),
        # 没给粒度 → 不拆
        ("2026年", "", date(2026, 9, 28), None),
        # **滚动窗口不拆**：用户问的就是那 7 天，拆成"最后一天 vs 前一天"是换了问题。
        # 注意这里 today 是周四 → 起点 9/17 也是周四，形状判据不会误判成"本周"；
        # 下面那条专门测"起点恰好是周一"的情况。
        ("近7天", "day", date(2026, 9, 24), None),
        ("近7天", "day", date(2026, 9, 28), None),
    ],
)
def test_last_sub_period(expr, grain, today, expected):
    """「2026年为什么跌」要比的是**这一年里的 9月比8月**，不是 2026 比 2025（同比）。"""
    from src.partition import last_sub_period

    slot = resolve_time(expr, today=today, tz="UTC")
    sub = last_sub_period(slot, grain)
    assert (_bounds(sub) if sub is not None else None) == expected


def test_last_sub_period_只看原话不认日期形状():
    """「近7天」在"今天恰好是周一"那天，起点也是周一——形状判据会把它认成"本周"，
    于是拆成"最后一天 vs 前一天"。只认原话里的周期词才躲得过这一条。
    """
    from src.partition import last_sub_period

    slot = resolve_time("近7天", today=date(2026, 9, 28), tz="UTC")  # 9/28 是周一
    assert _bounds(slot) == ("2026-09-21", "2026-09-27")
    assert last_sub_period(slot, "day") is None


def test_拆出来的最后一期能和前一期配上对照():
    from src.partition import last_sub_period, previous_period

    slot = resolve_time("2026年", today=date(2026, 9, 28), tz="UTC")
    sub = last_sub_period(slot, "month")
    assert sub is not None
    assert _bounds(sub) == ("2026-09-01", "2026-09-27")
    baseline = previous_period(sub)
    assert baseline is not None
    # 9 月只过了 27 天 → 对照是**上月同期** 8/1~8/27（27 天对 27 天）。
    # 注意不能是 8/5~8/31：那是"按长度往前位移"的结果，跟 9 月的日序对不上，
    # 而且会漏掉月初那几天——这一条正是靠"合成槽位的 expr 只描述自己的粒度"
    # 才成立的（写成「（2026年 内最后一期）」会让它又被当成一年）。
    assert _bounds(baseline) == ("2026-08-01", "2026-08-27")
    current_days = (
        date.fromisoformat("2026-09-27") - date.fromisoformat("2026-09-01")
    ).days + 1
    prev_days = (
        date.fromisoformat("2026-08-27") - date.fromisoformat("2026-08-01")
    ).days + 1
    assert current_days == prev_days == 27


def test_previous_period_handles_single_day():
    from src.partition import previous_period

    prev = previous_period(resolve_time("昨天", today=TODAY, tz="UTC"))
    assert prev is not None and prev.is_range is False
    assert prev.resolved == "2026-09-22"


def test_previous_period_multi_month_range_shifts_by_length():
    """「2026年1月到3月」是 90 天，**不是"一个月"**。

    它的起点是 1 号、话里也有「月」，按"一期"推会把对照算成 2025 年 12 月单月
    （31 天对 90 天）——比出来的差值全是假的。跨度校验必须拦住它。
    """
    from src.partition import previous_period

    slot = resolve_time("2026年1月到3月", today=date(2026, 4, 10), tz="UTC")
    prev = previous_period(slot)
    assert prev is not None
    days = (
        date.fromisoformat(prev.range_end) - date.fromisoformat(prev.range_start)
    ).days + 1
    assert days == 90
    assert prev.range_end == "2025-12-31"


def test_previous_period_crosses_year_boundary():
    from src.partition import previous_period

    prev = previous_period(resolve_time("2026-01-01", today=date(2026, 1, 5), tz="UTC"))
    assert prev is not None and prev.resolved == "2025-12-31"


def test_previous_period_rejects_broken_dates():
    """日期残缺时返回 None（让调用方如实说"算不出对照"），绝不猜一个日期。"""
    from src.models import TimeSlot
    from src.partition import previous_period

    assert previous_period(TimeSlot(expr="x", resolved="not-a-date")) is None
    assert previous_period(TimeSlot(expr="x", is_range=True, range_start="bad")) is None
