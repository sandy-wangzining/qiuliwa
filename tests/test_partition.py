"""时间解析与分区存在性测试。

重点是最后两条：分区没产出时必须明确失败，绝不降级成 0。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

import src.partition as partition_module
from src.datasource import FixtureDataSource, QueryCancelled
from src.partition import (
    PartitionCheckUnavailable,
    PartitionNotReady,
    _expected_hourly_count,
    format_partition,
    normalize_time_grain,
    resolve_partition_multi,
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


@pytest.mark.parametrize("today", [date(2027, 5, 1), date(2025, 3, 1), date(2026, 9, 27)])
def test_不带年的端点是继承上一个端点的年_而不是今天(today):
    """「2026年1月到3月」里的「3月」是 **2026 年** 3 月。

    以前只有"日"这一种端点做了继承，月一级的回退到 `today.year`——于是在 2027 年
    问「2026年1月到3月」会得到 2026-01 ~ **2027-03**：区间被静默拉长一年多，
    数字跟着错，扫描量还按区间线性放大（这个项目把"分区写宽"列为成本事故）。
    today 早于端点年份时更糟：反过来抛「起点晚于终点」，把一条合法请求判成看不懂。

    三种 today 必须得到**同一个**区间——这是最直接的照妖镜：旧代码只有
    "today 与起点同年"那一格是对的，所以 821 条测试全绿也照不出来。
    """
    slot = resolve_time("2026年1月到3月", today=today)
    assert (slot.range_start, slot.range_end) == ("2026-01-01", "2026-03-31"), today


def test_跨年的区间写不写年份结果要一致():
    """「2025年12月到2月」与「2025年12月到2026年2月」必须解析成**同一个**区间。

    以前这条判据是"没写年份就报错、让用户补年份"——理由是"自动滚次年会把真写反的
    区间变成一年的大区间"。那个担心是对的，但**修法可以更窄**：只在"末段月份
    小于起点月份"时才推次年（月份比起点小，本身就说明它落在后一年），
    同月反向的（`9月15日到9月1日`）仍然报错——见 `test_真写反的区间仍然报错而不是猜成跨年`。
    """
    inferred = resolve_time("2025年12月到2月", today=date(2027, 1, 10))
    explicit = resolve_time("2025年12月到2026年2月", today=date(2027, 1, 10))
    assert (inferred.range_start, inferred.range_end) == ("2025-12-01", "2026-02-28")
    assert (inferred.range_start, inferred.range_end) == (
        explicit.range_start,
        explicit.range_end,
    )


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
        ("每个月", "month"),
        ("各月", "month"),
        ("各个月", "month"),
        ("各个月份", "month"),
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


@pytest.mark.parametrize(
    "text",
    ["按产品", "按渠道", "国家", "平台", "app_name", "产品", "各app", "各产品", "各渠道"],
)
def test_业务维度不会被当成时间粒度(text):
    """认错方向的后果是"按产品拆"被当成按天分组——数字看着正常，但不是用户要的。

    「各」是粒度前缀，但只在前缀后面**正好是粒度词**时才算粒度：
    「各月」要认成月，「各app」「各产品」仍然是业务维度。
    """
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


@pytest.mark.parametrize(
    "pt,expected",
    [
        # 2025-12-29 是周一，属于 ISO **2026**-W01。按 `substr(pt,1,4)`（日历年）拼
        # 会得到 `2025-W1`——读的人以为是一年前那一周。
        ("20251229", "2026-W1"),
        ("20260101", "2026-W1"),  # 同一个 ISO 周的两天必须落到同一个标签上
        ("20230101", "2022-W52"),  # 反向：元旦落在上一个 ISO 年的最后一周
        ("20260611", "2026-W24"),  # 平常日子不受影响
    ],
)
def test_跨年周的标签用_iso_年(pt, expected):
    """ISO 周号不能配日历年。

    `weekofyear` 是 ISO 口径、`substr` 是日历口径，混用必然在跨年那一周打架：
    标签差一年，而 `bucket_bounds` 也照这个标签反解区间，于是那一期的"天数"
    跟着错一年。每年只影响一周的窗口，**只有恰好问到那一周时才会显形**。
    """
    expression, _ = time_grain_sql("week", "pt")
    # 把列引用换成字面量，就能对任意日期求值（fixture 里没有这些分区）
    result = FixtureDataSource().execute(f"SELECT {expression.replace('pt', repr(pt))} AS lbl")
    assert str(result.iloc[0]["lbl"]) == expected


def test_粒度表达式只碰分区列():
    """表达式只作用在分区列上，WHERE 里的分区裁剪才不会被破坏（不然就是全表扫描）。"""
    for grain in ("day", "week", "month", "quarter", "year"):
        expression, alias = time_grain_sql(grain, "pt")
        assert "pt" in expression
        assert alias.startswith("stat_")
        assert "select" not in expression.lower()


def test_小时分区的按天粒度先截到8位():
    """pt=yyyyMMddHH 的小时表：按天分组必须用 substr(pt,1,8)，不能直接用 pt。"""
    expression, alias = time_grain_sql("day", "pt", hourly=True)
    assert expression == "substr(pt, 1, 8)"
    assert alias == "stat_date"
    month, _ = time_grain_sql("month", "pt", hourly=True)
    assert month == "substr(substr(pt, 1, 8), 1, 6)"


def test_小时分区按天解析返回8位日边界():
    """一天 24 个小时分区都在才算完整；返回给调用方的是 8 位日边界。"""
    slot = resolve_time("2026-09-20", today=TODAY)
    checker = FakeChecker({f"20260920{hour:02d}" for hour in range(24)})
    start, end, _note = resolve_partition_or_raise(
        slot, "dwd_byteplus_event_hi", checker, hourly=True, is_cancelled=None,
    )
    assert (start, end) == ("20260920", "20260920")


def test_小时分区不足24小时不会被当成完整一天():
    slot = resolve_time("2026-09-20", today=TODAY)
    checker = FakeChecker({f"20260920{hour:02d}" for hour in range(23)})
    with pytest.raises(PartitionNotReady):
        resolve_partition_or_raise(
            slot, "dwd_byteplus_event_hi", checker, hourly=True, is_cancelled=None,
        )


def test_春令时23小时日按23个分区算完整():
    """2026-03-08 美东春令时只有 23 个墙钟小时；不能因此判成缺数。"""
    assert _expected_hourly_count("20260308", "America/New_York") == 23
    assert _expected_hourly_count("20261101", "America/New_York") == 24
    assert _expected_hourly_count("20260920", "America/New_York") == 24


class FakeChecker:
    def __init__(self, existing: set[str]) -> None:
        self.existing = existing

    def partition_exists(
        self, table: str, partition_key: str, value: str, *, is_cancelled=None
    ) -> bool:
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


@pytest.mark.parametrize(
    "expr,today,expected",
    [
        # 基准日 2026-09-26：「最近一个月」= 前一个月同日 ~ 昨天，含两端
        ("近1个月", date(2026, 9, 26), ("2026-08-26", "2026-09-25")),
        ("最近一个月", date(2026, 9, 26), ("2026-08-26", "2026-09-25")),
        ("近一月", date(2026, 9, 26), ("2026-08-26", "2026-09-25")),
        ("过去两个月", date(2026, 9, 26), ("2026-07-26", "2026-09-25")),
        ("近 一 个月", date(2026, 9, 26), ("2026-08-26", "2026-09-25")),
        ("近 3 个月", date(2026, 9, 26), ("2026-06-26", "2026-09-25")),
        # 短月取月末：3 月 31 日往前一个月是 2 月 28 日（闰年 2 月 29 日）
        ("近1个月", date(2026, 3, 31), ("2026-02-28", "2026-03-30")),
        ("近1个月", date(2024, 3, 31), ("2024-02-29", "2024-03-30")),
        ("近3个月", date(2026, 5, 31), ("2026-02-28", "2026-05-30")),
        # 跨年：1 月 31 日往前一个月是上一年 12 月 31 日
        ("近1个月", date(2026, 1, 31), ("2025-12-31", "2026-01-30")),
    ],
)
def test_近N个月是滚动自然月窗口(expr: str, today: date, expected: tuple[str, str]):
    """「最近一个月」这类口语和「近N个月」必须解析成同一个滚动窗口。

    起点是基准日往前 N 个自然月的**同日**，末端到昨天（数仓 T-1），含两端。
    短月要落到月末：3 月 31 日往前一个月是 2 月 28 日，不是溢出到 3 月 3 日——
    那会让区间悄悄缩一天，而 SQL、口径和图表都正常，只有分区字面量看得出来。
    """
    slot = resolve_time(expr, today=today)
    assert slot.is_range, f"{expr} 应该是一段区间，不是单日"
    assert (slot.range_start, slot.range_end) == expected, f"{today} 问「{expr}」"


@pytest.mark.parametrize(
    "expr,expected",
    [
        # 滚动自然月：基准日 2026-03-31 往前一个月的 31 日不存在，取 2 月 28 日
        ("最近一个月", ("2026-02-28", "2026-03-30")),
        ("近1个月", ("2026-02-28", "2026-03-30")),
        ("近一月", ("2026-02-28", "2026-03-30")),
        ("过去1个月", ("2026-02-28", "2026-03-30")),
        ("过去 1 个月", ("2026-02-28", "2026-03-30")),
        # 「过去2月」两种写法都是滚动两个月；「前2月」不在内（见下一条）
        ("过去2月", ("2026-01-31", "2026-03-30")),
        ("过去 2 月", ("2026-01-31", "2026-03-30")),
        ("过去两个月", ("2026-01-31", "2026-03-30")),
        ("过去2个月", ("2026-01-31", "2026-03-30")),
        # 固定天数：与滚动月不同，30 天就是 30 天，不按同日锚定
        ("过去30天", ("2026-03-01", "2026-03-30")),
        ("近30天", ("2026-03-01", "2026-03-30")),
        ("过去三十天", ("2026-03-01", "2026-03-30")),
        # 完整自然月与点名月份：2 月整月，不受「最近一个月」的短月钳位影响
        ("上月", ("2026-02-01", "2026-02-28")),
        ("上个月", ("2026-02-01", "2026-02-28")),
        ("上一个月", ("2026-02-01", "2026-02-28")),
        ("2月", ("2026-02-01", "2026-02-28")),
        ("2026年2月", ("2026-02-01", "2026-02-28")),
        # 本月：自然月至今，末端 T-1
        ("本月", ("2026-03-01", "2026-03-30")),
        # 半年 / 一年：按滚动月算；9 月没有 31 日，起点钳到 09-30
        ("最近半年", ("2025-09-30", "2026-03-30")),
        ("近半年", ("2025-09-30", "2026-03-30")),
        ("近一年", ("2025-03-31", "2026-03-30")),
        ("近3个月", ("2025-12-31", "2026-03-30")),
    ],
)
def test_2026_03_31基准日的月窗口口径(expr: str, expected: tuple[str, str]):
    """固定参照日算例：口径表里每一行的实际解析结果。

    「最近一个月」「上月」「2月」三者不可互换：前者是滚动窗口（02-28 ~ 03-30），
    后两者是完整自然月（02-01 ~ 02-28）。短月时滚动窗口会从 02-28 起算，
    和完整 2 月只共享这一天，但区间长度和语义都不同。
    """
    slot = resolve_time(expr, today=date(2026, 3, 31))
    assert slot.is_range, f"{expr} 应该是一段区间"
    assert (slot.range_start, slot.range_end) == expected, f"2026-03-31 问「{expr}」"


@pytest.mark.parametrize(
    "expr,expected",
    [
        # 相对词必须在去尾标点后的表达式上匹配：以前 `过去2月。` 匹配不上相对词，
        # 滑到日期端点被读成「2 月」整月（28 天），而正确答案是滚动两个月。
        ("过去2月。", ("2026-07-26", "2026-09-25")),
        ("过去7日。", ("2026-09-19", "2026-09-25")),
        ("过去30天。", ("2026-08-27", "2026-09-25")),
        ("近7天，", ("2026-09-19", "2026-09-25")),
        ("上个月！", ("2026-08-01", "2026-08-31")),
        # D4b：中文省略号、全角冒号与混排标点同样不能把相对词挤到日期端点。
        ("过去2月……", ("2026-07-26", "2026-09-25")),
        ("过去7日：", ("2026-09-19", "2026-09-25")),
        ("过去2月：。", ("2026-07-26", "2026-09-25")),
        ("过去7日……：", ("2026-09-19", "2026-09-25")),
    ],
)
def test_句末标点不改变相对时间窗口(expr: str, expected: tuple[str, str]):
    """句末标点是自然语言输入的一部分，不该把时间读成另一个窗口。

    `过去2月。` 曾静默查成 2026-02-01 ~ 02-28（fixture 合计 28），正确窗口是
    62；`过去7日。` 曾查成 09-07 一天。SQL 合法、分区存在，界面上看不出异常。
    """
    slot = resolve_time(expr, today=date(2026, 9, 26))
    assert slot.is_range, f"{expr} 应该是一段区间"
    assert (slot.range_start, slot.range_end) == expected, f"2026-09-26 问「{expr}」"


def test_带句末标点的相对时间与不带标点完全一致():
    """同一口径的带 / 不带标点写法必须解析成同一个窗口（含时间原话归一）。"""
    for bare, punctuated in [
        ("过去2月", "过去2月。"),
        ("过去2月", "过去2月……"),
        ("过去7日", "过去7日："),
        ("过去7日", "过去7日……："),
        ("过去30天", "过去30天。"),
        ("近1个月", "近1个月？"),
        ("昨天", "昨天。"),
        ("昨天", "昨天……"),
    ]:
        assert resolve_time(punctuated, today=date(2026, 9, 26)) == resolve_time(
            bare, today=date(2026, 9, 26)
        ), f"「{punctuated}」和「{bare}」解析不一致"


@pytest.mark.parametrize("expr", ["近0天", "近0日", "近0周"])
def test_近0天要报错而不是静默变成一天(expr: str):
    """和「近0个月」一样：无效数量直接报错，不能让「近0天」悄悄查昨天一天。"""
    with pytest.raises(ValueError, match="滚动天数必须是正整数"):
        resolve_time(expr, today=date(2026, 3, 31))


@pytest.mark.parametrize(
    "expr",
    ["从3月到", "3月1日到", "到3月", "截至3月", "3月1日到昨天", "自2026-09-01"],
)
def test_缺一端的区间要报错而不是静默当单日(expr: str):
    """只有一个端点、却带了区间连接词：说明用户想查区间，缺的另一端不能猜。

    以前「从3月到」会被当成整个 3 月、「3月1日到昨天」会被当成 3 月 1 日一天，
    SQL 和图表都正常，只有分区字面量能看出少了一半——这是最危险的静默错日期。
    """
    with pytest.raises(ValueError, match="只识别到一个端点"):
        resolve_time(expr, today=date(2026, 3, 31))


def test_两端齐全的显式区间仍然照常解析():
    """补端点校验不能误伤正常区间：显式日期和「月到月」都要走原路径。"""
    for expr, expected in [
        ("2026-03-01到2026-03-15", ("2026-03-01", "2026-03-15")),
        ("2026年1月到3月", ("2026-01-01", "2026-03-31")),
        ("9月1日到15日", ("2026-09-01", "2026-09-15")),
    ]:
        slot = resolve_time(expr, today=date(2026, 3, 31))
        assert (slot.range_start, slot.range_end) == expected, expr


def test_同一时刻按卡片时区算出的昨天可能不同(monkeypatch):
    """分区时区是卡片属性：UTC 2026-04-01 02:00，上海已是 4 月 1 日，纽约还是 3 月 31 日。"""
    fixed = datetime(2026, 4, 1, 2, 0, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed

    monkeypatch.setattr(partition_module, "datetime", FixedDateTime)
    assert partition_module.today_in("Asia/Shanghai") == date(2026, 4, 1)
    assert partition_module.today_in("America/New_York") == date(2026, 3, 31)
    assert resolve_time("昨天", tz="Asia/Shanghai").resolved == "2026-03-31"
    assert resolve_time("昨天", tz="America/New_York").resolved == "2026-03-30"
    shanghai = resolve_time("近1个月", tz="Asia/Shanghai")
    new_york = resolve_time("近1个月", tz="America/New_York")
    assert (shanghai.range_start, shanghai.range_end) == ("2026-03-01", "2026-03-31")
    assert (new_york.range_start, new_york.range_end) == ("2026-02-28", "2026-03-30")


@pytest.mark.parametrize(
    "expr,message",
    [
        ("近0个月", "正整数"),
        ("近-2月", "正整数"),
        ("近9999999个月", "早于 1 年"),
    ],
)
def test_滚动月数量非法时要中文报错而不是静默改口径(expr: str, message: str):
    """0 和负数不能被悄悄改成一个月的窗口；大到年份为负也不能交给底层报错。"""
    with pytest.raises(ValueError, match=message):
        resolve_time(expr, today=date(2026, 9, 26))


def test_前2月仍按日期端点解析而不是滚动月():
    """「前2月」有歧义（前两个自然月 / 前面的 2 月），不自动当成滚动月。"""
    slot = resolve_time("前2月", today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == ("2026-02-01", "2026-02-28")


def test_点名当前月也截到昨天():
    """只写「2月」且 2 月就是当前月时，末端同样按 T-1 截到昨天。"""
    slot = resolve_time("2月", today=date(2026, 2, 15))
    assert (slot.range_start, slot.range_end) == ("2026-02-01", "2026-02-14")


def test_上月跨年时取上一年十二月():
    """1 月问「上个月」要跨回上一年 12 月，不能落到今年 12 月。"""
    slot = resolve_time("上个月", today=date(2026, 1, 31))
    assert (slot.range_start, slot.range_end) == ("2025-12-01", "2025-12-31")


@pytest.mark.parametrize(
    "expr",
    ["近7日", "最近7日", "过去7日", "前7日", "近 7日", "近7天", "最近7天", "过去7天", "前7天"],
)
def test_近N日不能退化成当月某一天(expr: str):
    """「近7日」和「近7天」必须**完全等价**，都不能退化成"当月 7 号"单日。

    踩过的坑：`_DATE_TOKEN` 的裸 `cn_d`（`\\d{1,2}[日号]`）会把「近7日」里的「7日」
    当成日期端点，而 `parse_range_endpoints` 当时排在 `_PATTERNS` **之前**——
    于是「近7日」被读成**一天**（2026-09-07）而不是 7 天。

    为什么这个错特别坏：数字偏小 1/N，而**扫描量同步偏小**，所以成本门控抓不到；
    SQL 合法、分区存在、图表照出，界面上唯一的线索只有正文里那行
    "统计范围：`pt = '20260907'`"。属于这个项目定义的头号失败形态——跑通了但数不对。

    修法：`_match_relative` 排在端点解析**之前**。`_PATTERNS` 全是 `^...$` 全串锚定，
    区间写法（含"到/~/至"或两端日期）一条都匹配不上，所以先后换过来不会抢走区间。
    顺序本身另有扫描断言钉住（`tests/test_invariants.py`）。
    """
    slot = resolve_time(expr, today=TODAY)
    assert slot.is_range, f"{expr} 应该是一段区间，不是单日"
    assert (slot.range_start, slot.range_end) == ("2026-09-17", "2026-09-23"), expr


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
        resolve_time("昨天", today=TODAY), "omigo_dw.dws_user_login", checker,
        is_cancelled=None,
    )
    assert (start, end) == ("20260923", "20260923")
    assert note == ""


def test_partition_missing_falls_back_and_tells_user():
    """T-1 没产出时回退 T-2，并且明确告诉用户回退了。"""
    checker = FakeChecker({"20260922"})
    start, end, note = resolve_partition_or_raise(
        resolve_time("昨天", today=TODAY), "omigo_dw.dws_user_login", checker,
        is_cancelled=None,
    )
    assert (start, end) == ("20260922", "20260922")
    assert "尚未产出" in note and "20260922" in note


def test_partition_missing_raises_never_returns_zero():
    """最关键的一条：查不到就说查不到，绝不静默返回 0。"""
    checker = FakeChecker(set())
    with pytest.raises(PartitionNotReady) as exc:
        resolve_partition_or_raise(
            resolve_time("昨天", today=TODAY), "omigo_dw.dws_user_login", checker,
        is_cancelled=None,
    )
    message = str(exc.value)
    assert "没有数据" in message
    assert "这不是 0" in message


@pytest.mark.parametrize(
    "today,text,expected",
    [
        # 周期第一天问"本周/本月/今年/本季度"：整个周期都还没产出（数仓是 T-1，
        # 而 T-1 早于周期起点）→ 该退到**上一个完整周期**。
        # 以前这里会把末端顶回起点、让区间塌成一天，下游又只肯"从末端往回缩、
        # 不越出起点"，缩不动 → 直接报"数据未产出"，而用户要的是上一周/上个月。
        (date(2026, 9, 21), "本周", ("2026-09-14", "2026-09-20")),    # 周一
        (date(2026, 9, 1), "本月", ("2026-08-01", "2026-08-31")),     # 月初（8 月是 31 天）
        (date(2026, 1, 1), "今年", ("2025-01-01", "2025-12-31")),     # 元旦
        (date(2026, 10, 1), "本季度", ("2026-07-01", "2026-09-30")),  # 季初
        # 周期进行中：末端截到昨天，不往回退
        (date(2026, 9, 27), "本周", ("2026-09-21", "2026-09-26")),
        (date(2026, 9, 15), "本月", ("2026-09-01", "2026-09-14")),
        # 周期最后一天：末端就是昨天，边界不能多退
        (date(2026, 9, 27), "上月", ("2026-08-01", "2026-08-31")),
    ],
)
def test_周期第一天要退到上一个完整周期(today, text, expected):
    slot = resolve_time(text, today=today)
    assert (slot.range_start, slot.range_end) == expected, f"{today} 问「{text}」"


def test_任意区间没产出时不乱退(tmp_path):
    """反向：显式区间（"1月到3月"）拿不到"上一个周期"的定义，**不许瞎退**——
    宁可交给下游报"未产出"，也不要给一个用户没要的区间。"""
    slot = resolve_time("2027年1月到2027年3月", today=date(2026, 9, 27))
    assert (slot.range_start, slot.range_end) == ("2027-01-01", "2027-03-31")


def _always_exists():
    class _Checker:
        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return True

    return _Checker()


def test_周期被替换时要说明白():
    """问「今年」而今年还没有已产出的分区 → 退到上一个完整周期。

    退是对的，但**不能静默**：不说的话，图表标题会写"今年"而数据是去年，
    正文里唯一的线索是那串分区字面量——等于让用户自己去比对日期。
    这正是项目自己那条「两处不一致比两处都不给更糟」的反例。
    """
    slot = resolve_time("今年", today=date(2026, 1, 1))
    assert slot.note, "替换了却没说"
    assert "上一个完整周期" in slot.note and "2025-01-01" in slot.note

    # 那句话要**跟着数走**（串进 partition_note，而后者进回答正文和图表页）
    _start, _end, note = resolve_partition_or_raise(slot, "t", _always_exists(), is_cancelled=None)
    assert "上一个完整周期" in note
    assert "2025-01-01" in note


def test_没被替换时不要多话():
    """反向：周期正常（末端就是昨天）时说明必须是空的——多一句话也是噪音。"""
    assert resolve_time("本月", today=date(2026, 9, 15)).note == ""
    assert resolve_time("昨天", today=date(2026, 9, 15)).note == ""
    # 显式区间拿不到"上一个周期"的定义，不许瞎退，也不该编说明
    assert resolve_time("2027年1月到2027年3月", today=date(2026, 9, 27)).note == ""


@pytest.mark.parametrize(
    "expr,today,expected",
    [
        # 末段没写年、月份又比起点小 → 跨年（这是**正常写法**）
        ("2025年12月到2月", date(2027, 1, 10), ("2025-12-01", "2026-02-28")),
        ("12月到2月", date(2026, 6, 1), ("2026-12-01", "2027-02-28")),
        ("12月25日到1月5日", date(2026, 6, 1), ("2026-12-25", "2027-01-05")),
        # 同年的区间照旧（回归）
        ("2026年1月到3月", date(2027, 5, 1), ("2026-01-01", "2026-03-31")),
        ("9月1日到9月15日", date(2026, 6, 1), ("2026-09-01", "2026-09-15")),
    ],
)
def test_跨年区间要读成次年而不是判成写反(expr, today, expected):
    """「2025年12月到2月」是正常写法：末段落在**次年**。

    上一版把末端年份一律继承成起点年份 → 2025-02 早于起点 → 报「起点晚于终点，
    把顺序调一下」，而"调顺序"根本表达不出原意。修法是"末端没写年、且月份比起点小"
    时把年份 +1——条件刻意收窄，见下一条。
    """
    slot = resolve_time(expr, today=today)
    assert (slot.range_start, slot.range_end) == expected


@pytest.mark.parametrize(
    "expr,today",
    [
        # 同月、日反了：**真写反**，不能猜成跨年（那会变成一年的区间）
        ("9月15日到9月1日", date(2026, 6, 1)),
        # 年份是显式写的、还写反了：用户说了年份，不许替他改
        ("2025年12月到2025年2月", date(2027, 1, 10)),
        # **末段自己带相对词**（"上月"）：年份是它给的，不是继承来的，同样不许替他改。
        # 把它当"没写年份"去 +1 年，会静默放宽成 2026-09-15 ~ 2027-08-03（322 天），
        # 还附一句假的"末段没写年份"。
        ("9月15日到上月3日", date(2026, 9, 24)),
        ("12月1日到上月3日", date(2026, 12, 31)),
    ],
)
def test_真写反的区间仍然报错而不是猜成跨年(expr, today):
    """跨年那条修法的边界：**只有"末段月份 < 起点月份"才推次年**。

    放宽成"end < start 就 +1 年"的话，「9月15日到9月1日」会被悄悄读成
    2026-09-15 ~ 2027-09-01——区间写宽是这个项目明确列为成本事故的形态
    （数字错 + 扫描量按区间线性放大），宁可让用户重说一次。
    """
    with pytest.raises(ValueError, match="起点晚于终点"):
        resolve_time(expr, today=today)


@pytest.mark.parametrize(
    "expr,months",
    [
        ("12月到11月", 12),
        ("2月到1月", 12),
        ("9月15日到8月1日", 12),
        # 跨 4 个月：不是笔误、但也不是"跨元旦的季度"，同样不推（边界要一致）
        ("10月到1月", 4),
        ("12月到3月", 4),
    ],
)
def test_超过上限的跨年区间不许猜(expr: str, months: int):
    """「12月到11月」这类**分不清跨年还是写反**的写法，跨月数超过上限就不再自动推断。

    跨年那条规则本意是兼容「12月到2月」，但它分不出"跨年"和"把顺序写反了"——
    而代价不对称：一旦是笔误，区间被放到**近一年**，扫描量按区间线性放大，正是这个项目
    别处极力避免的成本事故形态。

    **判据是"跨几个月"（`13 - 起点月 + 终点月`），不是"多少天"。** 按天数卡会留下一个
    用户看不见的悬崖：`11月到1月`（91 天）和 `12月到2月`（89 天）都是三个月的跨年窗口，
    却一个要补年份、一个自动过。按跨月数算两条都是 3 个月，结论一致。
    见 `test_三个月的跨年窗口一律放行`。
    """
    with pytest.raises(ValueError) as excinfo:
        resolve_time(expr, today=date(2026, 9, 24))
    message = str(excinfo.value)
    assert "不自动推断" in message, message
    assert f"跨 {months} 个月" in message, "报错要把推断出来的跨月数说清楚"
    assert "写反" in message, "也要提示另一种可能（顺序写反了）"


@pytest.mark.parametrize(
    "expr,expected",
    [
        # 都是**三个月的跨年窗口**，必须**一律**自动推断（不能一个过一个不过）
        ("12月到2月", ("2026-12-01", "2027-02-28")),
        ("11月到1月", ("2026-11-01", "2027-01-31")),
        ("2025年12月到2月", ("2025-12-01", "2026-02-28")),
        ("2025年11月到1月", ("2025-11-01", "2026-01-31")),
    ],
)
def test_三个月的跨年窗口一律放行(expr: str, expected: tuple[str, str]):
    """同为"三个月的跨年窗口"，不能因为跨的月份不同就一个自动、一个要补年份。

    这条是防**回归**的：上一版按"天数 <= 90"卡，于是 `12月到2月`（89 天）过、
    `11月到1月`（91 天）被拒——两个都是正常的三个月跨年写法，用户看不出为什么。
    """
    slot = resolve_time(expr, today=date(2026, 9, 24))
    assert (slot.range_start, slot.range_end) == expected, expr


def test_相对词取文本里最靠左的那个():
    """同一句里有多个相对词时，基准取**文本里最靠前**的那个。

    按词表顺序取"第一个命中的"会看词表排列而不是用户怎么说：`今年和去年12月` 会拿
    "去年"当基准（词表里它靠前），而"今年"在文本里更靠前。同一个位置的相对词有时被用、
    有时被丢，用户完全看不出来。
    """
    from src.partition import _relative_base

    today = date(2026, 9, 24)
    assert _relative_base("今年和去年12月", today) == date(2026, 9, 1), "没取最靠左的"
    assert _relative_base("去年和今年12月", today) == date(2025, 9, 1)
    # 同一位置并列时取更长的词（`上一年` ⊂ `上一年度`）
    assert _relative_base("上一年度", today) == date(2025, 9, 1)
    assert _relative_base("上一年", today) == date(2025, 9, 1)
    assert _relative_base("没有相对词", today) is None


def test_跨年推断要说出来():
    """推断出来的年份必须写进 `note`——「替换了就要说出来」是这个项目自己的约定。

    不说的话，用户在正文里只看到一串分区字面量，得自己比对日期才知道系统按什么读的。
    """
    slot = resolve_time("2025年12月到2月", today=date(2027, 1, 10))
    assert "跨到次年" in slot.note and "2026-02-28" in slot.note, slot.note

    # 这句话要**跟着数走**（串进 partition_note，而后者进回答正文和图表页）
    _start, _end, note = resolve_partition_or_raise(slot, "t", _always_exists(), is_cancelled=None)
    assert "跨到次年" in note

    # 反向：**没推断就没有 note**（多一句话也是噪音）
    assert resolve_time("2026年1月到3月", today=date(2027, 5, 1)).note == ""
    assert resolve_time("9月1日到9月15日", today=date(2026, 6, 1)).note == ""


@pytest.mark.parametrize(
    "expr,why",
    [
        ("2025年12月到2月29日", "2月29日 落在非闰的 2025…… 端点的年份是继承来的，算不出这一天"),
        ("2025年12月到2月30日", "2月30日 哪天都不存在"),
        ("2026年13月到2月", "13 月不存在"),
    ],
)
def test_算不出来的日期端点要报错_不能静默丢掉(expr, why):
    """看起来像日期却算不出来的端点，**不能静默丢**——丢掉会让区间少一截。

    实测过的形状：`2025年12月到2月29日` 里的 `2月29日` 按继承的年份（2025，非闰）算不出来，
    端点被丢掉之后区间只剩 `2025年12月` 一个月——数字偏小、界面毫无异常，正是这个项目
    最怕的那类静默错区间。`2026年13月到2月` 更离谱：丢掉第一个端点之后拿第二个端点当起点。
    宁可说没看懂，让用户换一种写法（"不猜时间"）。
    """
    with pytest.raises(ValueError, match="不是一个有效日期"):
        resolve_time(expr, today=date(2026, 6, 1))


def test_报错建议要分两种情况给():
    """带年份的报"这一天不存在"，**只有**不带年份的才提"写明是哪一年"。

    旧文案一律说"请换一种写法（比如写明是哪一年）"——对 `2026年2月29日`
    （年份已经写明了）就是废话，用户照着做也没用。而 `2月29日` 恰恰是
    **继承来的年份**不是闰年，写明哪一年就真能用。
    """
    with pytest.raises(ValueError) as with_year:
        resolve_time("2026年2月29日", today=date(2026, 6, 1))
    assert "不是一个有效日期" in str(with_year.value)      # 既有测试按这句匹配
    assert "写明是哪一年" not in str(with_year.value), "年份已经写明了，这句是废话"

    with pytest.raises(ValueError) as no_year:
        resolve_time("2月29日", today=date(2026, 6, 1))
    assert "写明是哪一年" in str(no_year.value), "没写年份时才该给这条建议"

    # 但"写明哪一年"**只对闰日成立**：`2月30日` / `13月` 哪一年都没有，说了是白搭
    for expr in ("2月30日", "13月", "32日"):
        with pytest.raises(ValueError) as impossible:
            resolve_time(expr, today=date(2026, 6, 1))
        assert "写明是哪一年" not in str(impossible.value), f"{expr} 哪一年都不存在"


@pytest.mark.parametrize(
    "expr,expected",
    [
        # 带「上个月 / 上月」：日期必须落在**上个月**，而不是本月同一天
        ("上个月30日", ("2026-08-30", "2026-08-30")),
        ("上月7日", ("2026-08-07", "2026-08-07")),
        ("上个月的1号", ("2026-08-01", "2026-08-01")),
        # 带「去年 / 上一年」：年份必须退一年
        ("去年12月31日", ("2025-12-31", "2025-12-31")),
        ("上一年3月5日", ("2025-03-05", "2025-03-05")),
        ("去年7日", ("2025-09-07", "2025-09-07")),
        # 回归：本来就对的写法不许被改坏
        ("今年1月1日", ("2026-01-01", "2026-01-01")),
        ("这个月3号", ("2026-09-03", "2026-09-03")),
        ("本月1号", ("2026-09-01", "2026-09-01")),
    ],
)
def test_相对词加裸日期要用相对词做基准(expr: str, expected: tuple[str, str]):
    """`上月7日` 的「7日」、`去年12月31日` 的「12月31日」都是**不带年份**的端点。

    它们原先一律拿 `today` 兜底，于是「上个月的1号」查的是**本月**1号、
    「去年12月31日」查的是**今年**12月31日 —— 差一个月、甚至差一年。
    而界面上完全看不出来：那一问的 SQL、口径、图表全正常，**只有分区字面量**
    能看出查的是哪天。属于"静默错日期"，和「近7日」被读成当月 7 号同一类。

    修法：`_relative_base` 把「去年 / 上个月」这类相对词折算成**基准日**再兜底。
    这不是猜——`去年` 本身就是用户给出的年份信息。
    """
    slot = resolve_time(expr, today=TODAY)
    got = (slot.range_start, slot.range_end) if slot.is_range else (slot.resolved, slot.resolved)
    assert got == expected, expr


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("去年12月", ("2025-12-01", "2025-12-31")),
        ("前年12月", ("2024-12-01", "2024-12-31")),
        ("今年12月", ("2026-12-01", "2026-12-01")),   # 未来月份：塌成单日（既有行为，会走"分区未产出"）
    ],
)
def test_相对词加裸月份也用相对词做基准(expr: str, expected: tuple[str, str]):
    slot = resolve_time(expr, today=TODAY)
    assert (slot.range_start, slot.range_end) == expected, expr


def test_区间没有可用分区时那句说明也要带上():
    """跨年推断的 note 必须走进 `PartitionNotReady` 的文案里。

    它是用户**唯一**能看见的反馈：问「12月到2月」而今天是 6 月时，区间被读成明年冬天
    （全在未来），分区当然没有——只回一句"末端尚未产出、请指定更早的区间"，用户不知道
    系统是按"跨到次年"读的，也就想不到该写"2025年12月到2026年2月"。
    """
    slot = resolve_time("12月到2月", today=date(2026, 1, 15))
    assert slot.note, "推断出来了却没写说明"

    class _None:
        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return False

    with pytest.raises(PartitionNotReady) as excinfo:
        resolve_partition_or_raise(slot, "t", _None(), fallback_days=1, is_cancelled=None)
    assert "跨到次年" in str(excinfo.value), str(excinfo.value)


@pytest.mark.parametrize(
    "expr,expected",
    [
        # 两个端点各带各的相对词：第二个端点**不能**沿用第一个的年份
        ("去年6月到今年12月", ("2025-06-01", "2026-12-31")),
        ("去年12月到今年1月", ("2025-12-01", "2026-01-31")),
        ("前年12月到去年6月", ("2024-12-01", "2025-06-30")),
        # 第二个端点自己带相对词时，**不继承上一个端点的月份**
        ("上个月1号到本月1号", ("2026-08-01", "2026-09-01")),
        ("上月3日到上月10日", ("2026-08-03", "2026-08-10")),
        # 回归：第二个端点没写相对词时照旧继承上一个端点
        ("上月3日到10日", ("2026-08-03", "2026-08-10")),
        ("去年12月到2月", ("2025-12-01", "2026-02-28")),
    ],
)
def test_每个端点各归各段里的相对词(expr: str, expected: tuple[str, str]):
    """相对词的作用范围是**它自己那一段**，不是一个（第一个命中的）全局基准。

    只算一个全局基准时的静默错区间：`去年6月到今年12月` 读成
    2025-06 ~ **2025**-12——用户问的是到今年 12 月，少了一整年。
    另一种是"继承"盖过"本段相对词"：`上个月1号到本月1号` 里第二个端点的「本月」，
    被上一个端点的年月盖掉，读成 8-01 ~ **8-01**（塌成一天）。
    两种都只有分区字面量能看出来，SQL / 口径 / 图表全正常。
    """
    slot = resolve_time(expr, today=TODAY)
    assert slot.is_range, f"{expr} 应该是一段区间"
    assert (slot.range_start, slot.range_end) == expected, expr


@pytest.mark.parametrize(
    "expr,today,hint_days",
    [
        ("近7天", date(2026, 9, 24), 0),
        ("近90天", date(2026, 9, 24), 0),
        ("2026年1月到3月", date(2026, 9, 24), 0),
        ("近120天", date(2026, 9, 24), 120),
        ("2026年1月1日到2026年6月30日", date(2026, 9, 24), 181),
    ],
)
def test_扫的分区多到一定程度要先说一声(expr: str, today: date, hint_days: int):
    """事前成本预估：区间两端都是代码算的，"要扫几个分区"是确定性可算的。

    50GB 那道门控是**事后**的（MC 拒掉才生效、虽然不计费）；这条是**事前**的提醒——
    用户看到"要扫 181 个分区"还有机会把问题问窄。阈值取 90 个分区（日分区表上一个季度），
    低于它不吭声（多一句话也是噪音）。
    """
    slot = resolve_time(expr, today=today)
    _start, _end, note = resolve_partition_or_raise(slot, "t", _always_exists(), is_cancelled=None)
    if hint_days:
        assert f"{hint_days} 个分区" in note, note
        assert "扫描量" in note
    else:
        assert "个分区" not in note, f"没到阈值却提醒了：{note}"


def test_成本提醒与别的说明可以叠加():
    """一句是"时间被代码替换过"、一句是"要扫多少分区"——两句都要在，不能互相盖掉。"""
    # `今年` 在年初会被替换成"上一个完整周期"（带说明），而它又是 365 天的大区间
    slot = resolve_time("今年", today=date(2026, 1, 1))
    assert slot.note, "这条本来就会替换周期并说明"
    _s, _e, note = resolve_partition_or_raise(slot, "t", _always_exists(), is_cancelled=None)
    assert "完整周期" in note and "个分区" in note, note


# ---------------------------------------------------------------------------
# A1 区间完整性：中间缺天不能只探末端
# ---------------------------------------------------------------------------


class MetadataChecker:
    """带分区清单的数据源桩：区间检查用它一次拿全表分区。"""

    def __init__(self, values, *, error=None):
        self.values = set(values)
        self.error = error
        self.list_calls = 0
        self.probes: list[tuple[str, str]] = []

    def partition_exists(self, table, key, value, *, is_cancelled=None):
        self.probes.append((table, value))
        return value in self.values

    def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
        self.list_calls += 1
        if is_cancelled is not None and is_cancelled():
            raise QueryCancelled("已取消")
        if self.error is not None:
            raise self.error
        return sorted(self.values)


def _range_slot(text: str):
    return resolve_time(text, today=date(2026, 9, 26))


def test_区间中间缺天要失败而不是只探末端():
    slot = _range_slot("20260910到20260914")
    checker = MetadataChecker({"20260910", "20260911", "20260913", "20260914"})
    with pytest.raises(PartitionNotReady, match="缺少分区 20260912"):
        resolve_partition_or_raise(slot, "dwd_x", checker, is_cancelled=None)
    assert checker.probes == [], "有元数据时不该再逐点探测"


def test_请求起点早于历史时裁到有效起点并说明():
    slot = _range_slot("20260901到20260914")
    checker = MetadataChecker(
        {"20260910", "20260911", "20260912", "20260913", "20260914"}
    )
    start, end, note = resolve_partition_or_raise(slot, "dwd_x", checker, is_cancelled=None)
    assert (start, end) == ("20260910", "20260914")
    assert "早于" in note and "历史起点" in note and "2026-09-10" in note


def test_起点在历史内但缺失时不能当历史前缀裁掉():
    """历史 09-12 在、请求从 09-13 起：缺的 09-13 是内部断档，不是表没上线。"""
    slot = _range_slot("20260913到20260915")
    checker = MetadataChecker({"20260912", "20260914", "20260915"})
    with pytest.raises(PartitionNotReady, match="缺少分区 20260913"):
        resolve_partition_or_raise(slot, "dwd_x", checker, is_cancelled=None)


def test_末端未产出时在回退天数内找可用末端():
    slot = _range_slot("20260910到20260915")
    checker = MetadataChecker(
        {"20260910", "20260911", "20260912", "20260913", "20260914"}
    )
    start, end, note = resolve_partition_or_raise(
        slot, "dwd_x", checker, fallback_days=1, is_cancelled=None
    )
    assert (start, end) == ("20260910", "20260914")
    assert "尚未产出" in note and "20260914" in note


def test_末端回退超出上限要明确失败():
    slot = _range_slot("20260910到20260915")
    checker = MetadataChecker({"20260910", "20260911", "20260912", "20260913"})
    with pytest.raises(PartitionNotReady, match="回退 1 天也没有"):
        resolve_partition_or_raise(
            slot, "dwd_x", checker, fallback_days=1, is_cancelled=None
        )


def test_全无分区与没有元数据要分开():
    slot = _range_slot("20260910到20260914")
    with pytest.raises(PartitionNotReady, match="还没有任何分区"):
        resolve_partition_or_raise(slot, "dwd_x", MetadataChecker(set()), is_cancelled=None)

    class NoMetadata:
        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return True

    # 没有清单能力时退回旧探测：末端在就放行（fixture 未声明分区的表就是这样）
    start, end, _ = resolve_partition_or_raise(
        slot, "dwd_x", NoMetadata(), is_cancelled=None
    )
    assert (start, end) == ("20260910", "20260914")


def test_多表按共同区间核对且与表顺序无关():
    slot = _range_slot("20260910到20260914")
    values = {"20260910", "20260911", "20260912", "20260913", "20260914"}

    class PerTable:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return value in values

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            self.calls.append((table, key))
            return sorted(values)

    first, second = PerTable(), PerTable()
    forward = resolve_partition_multi(slot, ["a", "b"], first, is_cancelled=None)
    backward = resolve_partition_multi(slot, ["b", "a"], second, is_cancelled=None)
    assert forward[:2] == backward[:2] == ("20260910", "20260914")
    assert first.calls == [("a", "pt"), ("b", "pt")]
    assert second.calls == [("b", "pt"), ("a", "pt")]


def test_多表末端只有一张缺时找共同末端():
    slot = _range_slot("20260910到20260915")

    class PerTable:
        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return True

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            values = {"20260910", "20260911", "20260912", "20260913", "20260914"}
            if table == "a":
                values = values | {"20260915"}
            return sorted(values)

    start, end, note = resolve_partition_multi(
        slot, ["a", "b"], PerTable(), fallback_days=1, is_cancelled=None
    )
    assert (start, end) == ("20260910", "20260914")
    assert "尚未产出" in note


def test_多表分量中间缺天要失败():
    slot = _range_slot("20260910到20260914")

    class PerTable:
        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return True

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            values = {"20260910", "20260911", "20260912", "20260913", "20260914"}
            if table == "b":
                values = values - {"20260912"}
            return sorted(values)

    with pytest.raises(PartitionNotReady, match=r"b 在 .*缺少分区 20260912"):
        resolve_partition_multi(slot, ["a", "b"], PerTable(), is_cancelled=None)


class _OnlyExists:
    """旧式数据源桩：只实现了 partition_exists，没有分区清单能力。"""

    def __init__(self, values: dict[str, set[str]]):
        self.values = values

    def partition_exists(self, table, key, value, *, is_cancelled=None):
        return value in self.values.get(table, set())


def test_无元数据时必需分量中间缺天也要失败():
    """DP-04：只探首末会把「支付缺 20260602」静默当成完整区间。"""
    slot = _range_slot("20260601到20260603")
    all_days = {"20260601", "20260602", "20260603"}
    checker = _OnlyExists(
        {"pay": {"20260601", "20260603"}, "refund": all_days, "xmp": all_days}
    )
    with pytest.raises(PartitionNotReady, match=r"pay.*缺少分区 20260602"):
        resolve_partition_multi(
            slot,
            ["pay", "refund", "xmp"],
            checker,
            optional_tables=["refund"],
            is_cancelled=None,
        )


def test_无元数据时可选分量中间缺天写进注记():
    """DP-05：退款只有首末分区时，中间的 20260602 也必须按 0 计并注记。"""
    slot = _range_slot("20260601到20260603")
    all_days = {"20260601", "20260602", "20260603"}
    checker = _OnlyExists(
        {"pay": all_days, "refund": {"20260601", "20260603"}, "xmp": all_days}
    )
    start, end, note = resolve_partition_multi(
        slot,
        ["pay", "refund", "xmp"],
        checker,
        optional_tables=["refund"],
        is_cancelled=None,
    )
    assert (start, end) == ("20260601", "20260603")
    assert "20260602" in note and "按 0 计" in note
    assert "20260601" not in note, "存在的日期不该被列进缺天注记"


def test_无元数据时可选分量整天没有分区也要注记():
    slot = _range_slot("20260601到20260603")
    all_days = {"20260601", "20260602", "20260603"}
    checker = _OnlyExists({"pay": all_days, "refund": set(), "xmp": all_days})
    start, end, note = resolve_partition_multi(
        slot,
        ["pay", "refund", "xmp"],
        checker,
        optional_tables=["refund"],
        is_cancelled=None,
    )
    assert (start, end) == ("20260601", "20260603")
    assert "refund 在统计区间内没有分区，按 0 计" in note


def test_无元数据时历史起点之前的区间起点被钳制而不是报缺天():
    """「今年」在样例上从 6 月开始是正常的：起点钳到各表最早的共同日。"""
    slot = _range_slot("20260601到20260603")
    all_days = {"20260601", "20260602", "20260603"}
    checker = _OnlyExists(
        {
            "pay": {"20260602", "20260603"},
            "refund": all_days,
            "xmp": {"20260602", "20260603"},
        }
    )
    start, end, note = resolve_partition_multi(
        slot,
        ["pay", "refund", "xmp"],
        checker,
        optional_tables=["refund"],
        is_cancelled=None,
    )
    assert (start, end) == ("20260602", "20260603")
    assert "历史起点" in note and "实际从 2026-06-02 起算" in note


def test_多表重复物理表只取一次元数据():
    slot = _range_slot("20260910到20260912")
    checker = MetadataChecker({"20260910", "20260911", "20260912"})
    resolve_partition_multi(
        slot, ["sitindw.dwd_x", "`sitindw`.`dwd_x`"], checker, is_cancelled=None
    )
    assert checker.list_calls == 1, "同一张物理表不能因为写法不同枚举两遍"


@pytest.mark.parametrize(
    ("question", "multi"),
    [
        ("单表", False),
        ("多表", True),
    ],
)
def test_非日期占位分区不影响正常区间(question, multi):
    """M5：元数据里混有 `00000000` 时，两天区间不能抛 `year 0 is out of range`。"""
    slot = _range_slot("20260925到20260926")
    checker = MetadataChecker({"00000000", "20260925", "20260926"})
    if multi:
        start, end, _note = resolve_partition_multi(
            slot, ["a", "b"], checker, is_cancelled=None
        )
    else:
        start, end, _note = resolve_partition_or_raise(
            slot, "dwd_x", checker, is_cancelled=None
        )
    assert (start, end) == ("20260925", "20260926"), question


@pytest.mark.parametrize("multi", [False, True])
def test_元数据只有非日期分区时给明确错误(multi):
    """M5：全是占位分区时仍走既有的「不是 yyyymmdd」提示，而不是日期构造异常。"""
    slot = _range_slot("20260925到20260926")
    checker = MetadataChecker({"00000000"})
    with pytest.raises(PartitionNotReady, match="分区值不是 yyyymmdd"):
        if multi:
            resolve_partition_multi(slot, ["a", "b"], checker, is_cancelled=None)
        else:
            resolve_partition_or_raise(slot, "dwd_x", checker, is_cancelled=None)


def test_长区间元数据按表一次取回而不是逐日探测():
    days = {
        format_partition(date(2026, 1, 1) + timedelta(days=offset)) for offset in range(365)
    }
    slot = _range_slot("2026-01-01到2026-12-31")
    checker = MetadataChecker(days)
    start, end, _ = resolve_partition_or_raise(slot, "dwd_x", checker, is_cancelled=None)
    assert (start, end) == ("20260101", "20261231")
    assert checker.list_calls == 1 and checker.probes == []


def test_分区枚举失败按查不出来报而不是没数据():
    slot = _range_slot("20260910到20260914")
    error = PartitionCheckUnavailable("查不出分区列表：AccessDenied")
    with pytest.raises(PartitionCheckUnavailable):
        resolve_partition_or_raise(
            slot, "dwd_x", MetadataChecker(set(), error=error), is_cancelled=None
        )


def test_分区枚举要认取消():
    slot = _range_slot("20260910到20260914")
    with pytest.raises(QueryCancelled):
        resolve_partition_or_raise(
            slot, "dwd_x", MetadataChecker({"20260910"}), is_cancelled=lambda: True
        )


# ---------------------------------------------------------------------------
# C1 「9月1日以来 / 起 / 至今」= 起点到昨天
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr",
    [
        "9月1日以来", "9月1日起", "9月1日开始", "9月1日至今", "2026-09-01以来", "从9月1日起",
        # C1 第 8 轮：起点结构完整时，「从 / 自 / 自从」与括号注记不影响开口区间。
        "从9月1日以来", "自9月1日起", "自从9月1日起", "9月1日以来（含）",
        # D4b：省略号 / 全角冒号不能把开口区间挤成 09-01 单日。
        "9月1日以来……", "9月1日以来：", "9月1日以来……：",
    ],
)
def test_开口后缀解析成起点到昨天(expr: str):
    slot = resolve_time(expr, today=date(2026, 9, 26))
    assert slot.is_range
    assert (slot.range_start, slot.range_end) == ("2026-09-01", "2026-09-25")


@pytest.mark.parametrize("expr", ["大概9月1日以来", "大约从9月1日起"])
def test_开口区间起点前有没读懂的内容时要澄清(expr: str):
    """起点结构不完整时不能替用户把末端截到昨天（C1 第 8 轮）。"""
    with pytest.raises(ValueError, match="开口区间"):
        resolve_time(expr, today=date(2026, 9, 26))


@pytest.mark.parametrize("expr", ["2026-09-26以来", "2026-10-01以来", "9月26日至今"])
def test_开口后缀的起点在未来或当天时要澄清(expr: str):
    with pytest.raises(ValueError, match="才有产出"):
        resolve_time(expr, today=date(2026, 9, 26))


@pytest.mark.parametrize(
    "expr",
    [
        "9月1日-", "9月1日 —", "9月1日－", "9月1日−", "9月1日-。", "9月1日－。",
        "从9月1日到", "截至9月25日", "自2026-09-01",
        # D4b：省略号 / 全角冒号 / 混排标点之后的横线仍是残缺区间，不能缩成单日。
        "9月1日-……", "9月1日-：", "9月1日-……。", "9月1日-【",
    ],
)
def test_残缺区间仍然拒绝(expr: str):
    with pytest.raises(ValueError, match="只识别到一个端点"):
        resolve_time(expr, today=date(2026, 9, 26))


@pytest.mark.parametrize(
    "expr",
    [
        "截止9月25日",
        "截止到9月25日",
        "截至9月25日",
        "9月25日前",
        "9月25日之前",
        "9月25日以前",
        "9月25日前。",
        # C1：截止前缀与日期之间允许半角 / 全角冒号。
        "截止：9月25日",
        "截止:9月25日",
        "截至：9月25日",
        "截至:9月25日",
        "截止到：9月25日",
        # C1：端点后的同类上界限定（止 / 为止 / 为截止）与括号里的含 / 不含。
        "9月25日为止",
        "9月25日止",
        "9月25日截止",
        "9月25日及以前",
        "9月25日为截止",
        "9月25日（含）前",
        "9月25日(含)前",
        "9月25日（不含）前",
        "9月25日(不含)之前",
        "9月25日（含）为止",
        # C1：写成「截止日期」的同类上界前缀。
        "截止日期9月25日",
        "截止日期为9月25日",
        # C1 第 8 轮：常见的日期标签 / 系词，以及「含 / 不含当日」注记。
        "截止日期是9月25日",
        "截止日为9月25日",
        "截止时间为9月25日",
        "截止日期：9月25日",
        "9月25日（不含当日）之前",
        "9月25日(不含当天)之前",
        "9月25日（含当日）前",
        # 括号里重复的结束日只是注记，不是第二个端点。
        "9月25日之前（含9月25日）",
        "9月25日之前(不含9月25日)",
    ],
)
def test_只有上界的单端写法要请用户补起点(expr: str):
    """C1：截止/截至 + 日期、日期 + 前/之前/止/为止 只给了上界。

    以前这些写法会退化成 09-25 单日静默执行：用户以为在查「到某天为止」的累计，
    实际只拿到那一天。起点没有语义默认值，只能拒绝并请用户补。
    第 7 轮补齐了冒号、`为止 / 止 / 为截止` 和 `(含) / (不含)` 限定；
    第 8 轮补齐「截止日期是 / 截止日为」和「含 / 不含当日」注记，
    并让括号里重复的结束日不再冒充第二个端点。
    """
    with pytest.raises(ValueError, match="缺少起点"):
        resolve_time(expr, today=date(2026, 9, 26))


@pytest.mark.parametrize(
    "expr",
    [
        "9月25日左右", "大约9月25日", "大概在9月25日", "9月25日前后",
        "9月25日以后", "9月25日之后", "9月25日下午",
    ],
)
def test_单端日期带没读懂的修饰时要补全口径(expr: str):
    """C1 第 8 轮：单日/月/年必须完整匹配，不能从没读懂的句子里挑一个日期。

    `9月25日以后` 这类下界写法只给了一个日期、其余部分没读懂；以前会静默查成
    09-25 单日，用户以为查的是「从这天起」，实际只拿到一天。起点或终点不能猜，
    只能请用户补全口径。
    """
    with pytest.raises(ValueError, match="请补全时间口径"):
        resolve_time(expr, today=date(2026, 9, 26))


def test_含不含的括号注记不算第二个区间端点():
    """C1 第 8 轮：括号里的「含 / 不含」是对同一个端点的说明，不是另一个端点。"""
    same_day = resolve_time("9月25日（含9月25日）", today=date(2026, 9, 26))
    assert not same_day.is_range and same_day.resolved == "2026-09-25"
    same_today = resolve_time("9月25日（含当日）", today=date(2026, 9, 26))
    assert not same_today.is_range and same_today.resolved == "2026-09-25"
    ranged = resolve_time("9月1日到9月25日（含9月25日）", today=date(2026, 9, 26))
    assert (ranged.range_start, ranged.range_end) == ("2026-09-01", "2026-09-25")
    start_echo = resolve_time("9月1日（含9月1日）到9月25日", today=date(2026, 9, 26))
    assert (start_echo.range_start, start_echo.range_end) == ("2026-09-01", "2026-09-25")
    end_today = resolve_time("9月1日到9月25日（含当日）", today=date(2026, 9, 26))
    assert (end_today.range_start, end_today.range_end) == ("2026-09-01", "2026-09-25")


@pytest.mark.parametrize(
    "expr",
    [
        "9月1日到9月25日（不含9月25日）",
        "9月1日（不含当日）到9月25日",
        "9月25日（不含当日）",
        "9月1日到9月25日（不含9月20日）",
        "9月1日到9月25日（含9月20日）",
        "9月1日以来（不含当日）",
    ],
)
def test_不含或与端点矛盾的注记不能静默执行(expr: str):
    """C1 第 8 轮追加：括号注记排除了某天或复述了区间外的日期时不能遮掉就跑。

    `（不含9月25日）` 与闭区间端点矛盾；`（不含当日）` 会改变起点或终点；
    `（含9月20日）` 复述的不是任何一个端点。这些都请用户写出实际区间。
    """
    with pytest.raises(ValueError, match="实际要包含的起止日期"):
        resolve_time(expr, today=date(2026, 9, 26))


def test_上界判定不影响单日_前2月与开口区间():
    """补上界校验不能误伤既有写法：单日、前2月、以来、完整区间、相对基准照旧。"""
    single = resolve_time("9月25日", today=date(2026, 9, 26))
    assert not single.is_range and single.resolved == "2026-09-25"
    iso = resolve_time("2026-09-25", today=date(2026, 9, 26))
    assert not iso.is_range and iso.resolved == "2026-09-25"
    feb = resolve_time("前2月", today=date(2026, 9, 26))
    assert (feb.range_start, feb.range_end) == ("2026-02-01", "2026-02-28")
    opened = resolve_time("9月1日以来", today=date(2026, 9, 26))
    assert (opened.range_start, opened.range_end) == ("2026-09-01", "2026-09-25")
    ranged = resolve_time("9月1日到9月25日", today=date(2026, 9, 26))
    assert (ranged.range_start, ranged.range_end) == ("2026-09-01", "2026-09-25")
    # 明确的相对基准与单位后缀仍然是完整的单日 / 单月 / 单年。
    last_year = resolve_time("去年12月31日", today=date(2026, 9, 26))
    assert not last_year.is_range and last_year.resolved == "2025-12-31"
    last_month = resolve_time("上个月7日", today=date(2026, 9, 26))
    assert not last_month.is_range and last_month.resolved == "2026-08-07"
    month = resolve_time("8月份", today=date(2026, 9, 26))
    assert (month.range_start, month.range_end) == ("2026-08-01", "2026-08-31")
    year = resolve_time("2025年度", today=date(2026, 9, 26))
    assert (year.range_start, year.range_end) == ("2025-01-01", "2025-12-31")


@pytest.mark.parametrize("expr", ["过去2月-", "过去2月-【", "过去7日：-"])
def test_相对窗口读不完整时不回落到日期端点(expr: str):
    """明确写了相对数量却整句没读懂：不能把「2月」「7日」当日历日期查。"""
    with pytest.raises(ValueError, match="相对时间窗口"):
        resolve_time(expr, today=date(2026, 9, 26))


def test_前2月仍按既有语义读作二月():
    """兜底只针对「近 / 最近 / 过去」；「前2月」保持既有按 2 月解析的兼容行为。"""
    slot = resolve_time("前2月", today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == ("2026-02-01", "2026-02-28")


def test_开口词后跟陌生字符时拒绝而不是当单日():
    with pytest.raises(ValueError, match="开口区间"):
        resolve_time("9月1日以来【", today=date(2026, 9, 26))


def test_普通单日和显式区间不受开口后缀影响():
    single = resolve_time("9月1日", today=date(2026, 9, 26))
    assert not single.is_range and single.resolved == "2026-09-01"
    ranged = resolve_time("9月1日到9月15日", today=date(2026, 9, 26))
    assert (ranged.range_start, ranged.range_end) == ("2026-09-01", "2026-09-15")


# ---------------------------------------------------------------------------
# C1 第 9 轮：开口尾段、括号分区与双端区间两侧的完整语法
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("expr", ["9月1日下午起", "9月1日不含当天起"])
def test_开口后缀与日期之间的限定时要澄清(expr: str):
    """C1 第 9 轮：日期和「起 / 以来」之间还有限定词时不能丢掉它。

    以前只校验起点前的内容，句末只要有开口词就按 09-01 ~ 昨天执行：
    `9月1日下午起` 的「下午」、`9月1日不含当天起` 的「不含当天」都被静默丢弃，
    用户以为排除了当天，实际却从 09-01 起算。
    """
    with pytest.raises(ValueError, match="开口区间"):
        resolve_time(expr, today=date(2026, 9, 26))


def test_开口后缀允许单位修饰且排除首日的对照仍正确():
    day = resolve_time("9月2日起", today=date(2026, 9, 26))
    assert (day.range_start, day.range_end) == ("2026-09-02", "2026-09-25")
    month = resolve_time("9月份以来", today=date(2026, 9, 26))
    assert (month.range_start, month.range_end) == ("2026-09-01", "2026-09-25")
    year = resolve_time("2026年以来", today=date(2026, 9, 26))
    assert (year.range_start, year.range_end) == ("2026-01-01", "2026-09-25")


@pytest.mark.parametrize(
    "expr",
    [
        # 注释里换了基准：只扫数字 token 会把「去年9月25日」当成今年的端点。
        "9月1日到9月25日（含去年9月25日）",
        # 排除条件与闭区间矛盾，忽略它会查成 09-01 ~ 09-20。
        "9月1日到9月25日（除外9月20日）",
        # 未闭合 / 没有「含」的括号里的日期不能冒充终点。
        "9月1日到9月25日（9月20日",
        "9月1日到9月25日（9月20日）",
    ],
)
def test_括号内容先隔离且只接受同义正说(expr: str):
    """C1 第 9 轮：所有中英文括号先隔离，只有无歧义的正向说明能当注记。

    `含去年9月25日` 换了基准、`除外9月20日` 改了区间、未闭合括号里的日期
    都不能参与端点计数；一律请用户写出实际要包含的起止日期。
    """
    with pytest.raises(ValueError, match="实际要包含的起止日期"):
        resolve_time(expr, today=date(2026, 9, 26))


def test_同义括号注记与合法区间写法仍然通过():
    """补括号校验不能误伤既有契约：含当日 / 同端点复述 / 常见双端格式照旧。"""
    end_today = resolve_time("9月1日到9月25日（含当天）", today=date(2026, 9, 26))
    assert (end_today.range_start, end_today.range_end) == ("2026-09-01", "2026-09-25")
    end_echo = resolve_time("9月1日到9月25日（含9月25日）", today=date(2026, 9, 26))
    assert (end_echo.range_start, end_echo.range_end) == ("2026-09-01", "2026-09-25")
    start_echo = resolve_time("9月1日（含9月1日）到9月25日", today=date(2026, 9, 26))
    assert (start_echo.range_start, start_echo.range_end) == ("2026-09-01", "2026-09-25")
    # 「去年」注记在去年区间里就是同语义复述，按注记自己的基准解析后能用。
    last_year = resolve_time(
        "2025年9月1日到2025年9月25日（含去年9月25日）", today=date(2026, 9, 26)
    )
    assert (last_year.range_start, last_year.range_end) == ("2025-09-01", "2025-09-25")
    # 文档明确支持的双端格式与端点继承不能被两侧语法校验误伤。
    for expr, window in [
        ("2026-09-01到2026-09-15", ("2026-09-01", "2026-09-15")),
        ("从2026-09-01到2026-09-15", ("2026-09-01", "2026-09-15")),
        ("20260901~20260915", ("2026-09-01", "2026-09-15")),
        ("9月1日到15日", ("2026-09-01", "2026-09-15")),
        ("2026年1月到3月", ("2026-01-01", "2026-03-31")),
        ("上个月1号到本月1号", ("2026-08-01", "2026-09-01")),
        ("上月3日到10日", ("2026-08-03", "2026-08-10")),
    ]:
        slot = resolve_time(expr, today=date(2026, 9, 26))
        assert (slot.range_start, slot.range_end) == window, expr


@pytest.mark.parametrize(
    "expr",
    [
        "大约9月1日到9月25日",       # 起点前有没读懂的内容
        "9月1日大概到9月25日",       # 两个端点之间有没读懂的内容
        "9月1日到9月25日左右",       # 终点后有没读懂的内容
        "9月1日 9月25日",           # 两个日期并排，没有区间连接词
        "9月1日到9月10日到9月25日",  # 多出来的日期没法确定口径
    ],
)
def test_双端区间两侧和中间只接受明确语法(expr: str):
    """C1 第 9 轮：双端区间也要核对 token 之间及两侧，不能见到日期就取首尾。"""
    with pytest.raises(ValueError, match="请写明起止日期"):
        resolve_time(expr, today=date(2026, 9, 26))


# ---------------------------------------------------------------------------
# C1 第 10 轮：注记按最终端点校验、相对基准词空白变体、括号日期分隔符
# ---------------------------------------------------------------------------


def test_跨年回卷后的端点才是括号注记的比较对象():
    """C1.1：先确定跨年后的端点，再按最终窗口校验括号注记。

    基准 2026-03-26。`去年12月1日到2月25日` 的末段会滚到 2026-02-25：
    `（含去年2月25日）` 指向 2025-02-25（区间外），以前却和回卷前的端点
    "对上"后静默执行；`（含今年2月25日）` 才与最终端点同义，以前反被误拒。
    """
    window = ("2025-12-01", "2026-02-25")
    for expr in (
        "去年12月1日到2月25日",
        "去年12月1日到2月25日（含今年2月25日）",
        # 无年份的同日复述用**最终端点**所在的年，而不是调整前的 2025 年。
        "去年12月1日到2月25日（含2月25日）",
    ):
        slot = resolve_time(expr, today=date(2026, 3, 26))
        assert (slot.range_start, slot.range_end) == window, expr
    with pytest.raises(ValueError, match="括号注记与查询区间不一致"):
        resolve_time("去年12月1日到2月25日（含去年2月25日）", today=date(2026, 3, 26))
    # 显式年份的同一窗口、起点注记和月份端点同样按最终端点比对。
    explicit = resolve_time(
        "2025年12月1日到2026年2月25日（含2月25日）", today=date(2026, 3, 26)
    )
    assert (explicit.range_start, explicit.range_end) == window
    start_echo = resolve_time(
        "去年12月1日（含去年12月1日）到2月25日", today=date(2026, 3, 26)
    )
    assert (start_echo.range_start, start_echo.range_end) == window
    month = resolve_time("2025年12月到2月（含2月）", today=date(2026, 3, 26))
    assert (month.range_start, month.range_end) == ("2025-12-01", "2026-02-28")
    with pytest.raises(ValueError, match="括号注记与查询区间不一致"):
        resolve_time("2025年12月到2月（含去年2月）", today=date(2026, 3, 26))


def test_相对基准词内部空格在校验和日期换算里是同一个词():
    """C1.2：`本 月` 这类空白变体不能只在校验里剥空格通过、换算时又读不到。

    基准 2026-09-26。以前连接段校验剥掉空格后接受「本月」，端点解析读原文
    却认不出它，末段静默继承上月 → 查成 08-20 ~ 08-25（6 天），实际应为
    08-20 ~ 09-25（37 天）。词内空白按同一别名合并后，校验与解析看到同一份基准。
    """
    for expr in (
        "上个月20日到本 月25日",
        "上 个月20日到本 月25日",
        "上个月20日到本 月25日（含本 月25日）",
    ):
        slot = resolve_time(expr, today=date(2026, 9, 26))
        assert (slot.range_start, slot.range_end) == ("2026-08-20", "2026-09-25"), expr
    # 不支持的拼写仍然拒绝：基准词里夹了别的字，或注记换了基准。
    with pytest.raises(ValueError, match="没能完整读懂"):
        resolve_time("上个月20日到本季度25日", today=date(2026, 9, 26))
    with pytest.raises(ValueError, match="括号注记与查询区间不一致"):
        resolve_time("上个月20日到本 月25日（含上月25日）", today=date(2026, 9, 26))


def test_括号复述的日期保留自身分隔符():
    """C1.3：括号里的日期按同一日期 token 解析，不能先剥点号。

    基准 2026-09-26。以前 `（含2026.9.25）` 先被剥成 7 位数字 `2026925`，
    把合法同义复述误判成没读懂而拒绝。日期内部的 `. / - /` 属于 token 本身，
    只校验 token 两侧的空白、标点和基准词；坏语法仍然拒绝。
    """
    window = ("2026-09-01", "2026-09-25")
    for expr in (
        "2026.9.1到2026.9.25（含2026.9.25）",
        "2026/9/1到2026/9/25（含2026/9/25）",
        "2026-9-1到2026-9-25（含2026-9-25）",
        "20260901到20260925（含20260925）",
        "2026.9.1到2026.9.25（含 2026.9.25 ）",
        "2026.9.1到2026.9.25（含9月25日）",
    ):
        slot = resolve_time(expr, today=date(2026, 9, 26))
        assert (slot.range_start, slot.range_end) == window, expr
    # 不一致、token 两侧有没读懂的内容、以及日期后缀多字，都不能静默放行。
    for expr in (
        "2026.9.1到2026.9.25（含2026.9.26）",
        "2026.9.1到2026.9.25（含约2026.9.25）",
        "2026.9.1到2026.9.25（含2026.9.25日）",
    ):
        with pytest.raises(ValueError, match="实际要包含的起止日期"):
            resolve_time(expr, today=date(2026, 9, 26))


# ---------------------------------------------------------------------------
# D3b / D2b / C2 / A5
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr",
    [
        "近-2日", "近-2天", "近1.5月", "过去2.5个月", "近−2日", "近－2日", "近1．5月",
        # 省略整数位的小数与全角加号：以前会滑到日期端点，被读成 5 月 / 09-02。
        "近.5月", "近．5月", "近＋2日",
    ],
)
def test_负数或小数的相对数量要报错(expr: str):
    with pytest.raises(ValueError, match="正整数"):
        resolve_time(expr, today=date(2026, 9, 26))


@pytest.mark.parametrize("expr", ["过去一月半", "近1年半", "最近2月半"])
def test_未声明的半单位组合要报错(expr: str):
    with pytest.raises(ValueError, match="半"):
        resolve_time(expr, today=date(2026, 9, 26))


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("近2月", ("2026-07-26", "2026-09-25")),
        ("近半年", ("2026-03-26", "2026-09-25")),
        ("近7日", ("2026-09-19", "2026-09-25")),
    ],
)
def test_合法相对窗口不受数量校验误伤(expr: str, expected: tuple[str, str]):
    slot = resolve_time(expr, today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == expected


@pytest.mark.parametrize(
    "expr,today,expected",
    [
        ("上一个月7日", date(2026, 9, 26), ("2026-08-07", "")),
        ("上个月的7日", date(2026, 9, 26), ("2026-08-07", "")),
        ("上一个月1日到上一个月7日", date(2026, 9, 26), ("2026-08-01", "2026-08-07")),
        ("上一个月7日", date(2026, 1, 15), ("2025-12-07", "")),
    ],
)
def test_上一个月加裸日期用同一别名做基准(expr: str, today: date, expected: tuple[str, str]):
    slot = resolve_time(expr, today=today)
    start = slot.range_start if slot.is_range else slot.resolved
    end = slot.range_end if slot.is_range else ""
    assert (start, end) == expected


def test_单位内部有空格的中文数量也认():
    slot = resolve_time("近 一 个 月", today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == ("2026-08-26", "2026-09-25")


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("20260912到20260925", ("2026-09-12", "2026-09-25")),
        ("20260912至20260925", ("2026-09-12", "2026-09-25")),
        ("从20260912到20260925", ("2026-09-12", "2026-09-25")),
        ("20260912—20260925", ("2026-09-12", "2026-09-25")),
        ("2026-09-12到2026-09-25", ("2026-09-12", "2026-09-25")),
    ],
)
def test_紧凑日期紧贴中文连接词也能识别(expr: str, expected: tuple[str, str]):
    slot = resolve_time(expr, today=date(2026, 9, 26))
    assert (slot.range_start, slot.range_end) == expected


def test_回退天数为_0_时末端缺失直接失败():
    slot = _range_slot("20260910到20260915")
    checker = MetadataChecker({"20260910", "20260911", "20260912", "20260913", "20260914"})
    with pytest.raises(PartitionNotReady, match="回退 0 天也没有"):
        resolve_partition_or_raise(
            slot, "dwd_x", checker, fallback_days=0, is_cancelled=None
        )


def test_区间只有一天时按单日覆盖核对():
    slot = _range_slot("20260914到20260914")
    assert slot.is_range and slot.range_start == slot.range_end
    checker = MetadataChecker({"20260914"})
    start, end, _ = resolve_partition_or_raise(slot, "dwd_x", checker, is_cancelled=None)
    assert (start, end) == ("20260914", "20260914")


def test_区间最后一天缺失时不会退到起点之前():
    """start == end 的区间末端缺失时，回退不能返回一个起止倒置的区间。"""
    slot = _range_slot("20260914到20260914")
    checker = MetadataChecker({"20260913"})
    with pytest.raises(PartitionNotReady):
        resolve_partition_or_raise(slot, "dwd_x", checker, fallback_days=1, is_cancelled=None)


def test_多表真单日缺末端时逐日点查共同分区而不是翻全量清单():
    """A1 回归：多表「昨天」在两张表都有 09-25、独缺 09-26 时要回退。

    真单日走的是「表数 × 回退天数」次 `partition_exists`，不是每张表翻一遍
    全量分区清单——后者在 365 天的表上是几百次元数据 RPC。
    """
    slot = resolve_time("20260926", today=date(2026, 9, 27))
    assert not slot.is_range

    class PerTable:
        def __init__(self):
            self.values = {
                "a": {"20260925", "20260924"},
                "b": {"20260925", "20260924"},
            }
            self.probes: list[tuple[str, str]] = []
            self.list_calls = 0

        def partition_exists(self, table, key, value, *, is_cancelled=None):
            self.probes.append((table, value))
            return value in self.values[table]

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            self.list_calls += 1
            return sorted(self.values[table])

    checker = PerTable()
    start, end, note = resolve_partition_multi(
        slot, ["a", "b"], checker, fallback_days=1, is_cancelled=None
    )
    assert (start, end) == ("20260925", "20260925")
    assert "20260926 分区尚未产出" in note and "回退到 20260925" in note
    assert checker.list_calls == 0, "真单日不该翻全量分区清单"
    assert checker.probes == [
        ("a", "20260926"),
        ("b", "20260926"),
        ("a", "20260925"),
        ("b", "20260925"),
    ], "每天每张表各点查一次，顺序稳定、不短路"


def test_多表单日回退与表顺序无关():
    slot = resolve_time("20260926", today=date(2026, 9, 27))

    class PerTable:
        def __init__(self):
            self.values = {
                "a": {"20260925"},
                "b": {"20260925"},
            }

        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return value in self.values[table]

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            return sorted(self.values[table])

    forward = resolve_partition_multi(
        slot, ["a", "b"], PerTable(), fallback_days=1, is_cancelled=None
    )
    backward = resolve_partition_multi(
        slot, ["b", "a"], PerTable(), fallback_days=1, is_cancelled=None
    )
    assert forward[:2] == backward[:2] == ("20260925", "20260925")


def test_多表单日回退为_0_时缺末端直接失败且只点查请求日():
    slot = resolve_time("20260926", today=date(2026, 9, 27))

    class PerTable:
        def __init__(self):
            self.probes: list[tuple[str, str]] = []

        def partition_exists(self, table, key, value, *, is_cancelled=None):
            self.probes.append((table, value))
            return value == "20260925"

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            return ["20260925"]

    checker = PerTable()
    with pytest.raises(PartitionNotReady, match="回退 0 天也没有"):
        resolve_partition_multi(
            slot, ["a", "b"], checker, fallback_days=0, is_cancelled=None
        )
    assert checker.probes == [("a", "20260926"), ("b", "20260926")]


def test_多表单日两表都没有共同回退日时明确失败():
    slot = resolve_time("20260926", today=date(2026, 9, 27))

    class PerTable:
        def partition_exists(self, table, key, value, *, is_cancelled=None):
            return value in {"20260924"} and table == "a"

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            return ["20260924"] if table == "a" else []

    with pytest.raises(PartitionNotReady, match="回退 1 天也没有所有分量表都齐"):
        resolve_partition_multi(
            slot, ["a", "b"], PerTable(), fallback_days=1, is_cancelled=None
        )


def test_显式单日区间仍不越过起点回退():
    """`20260926到20260926` 是**区间**：塌成一天时也不许回退到 09-25。"""
    slot = _range_slot("20260926到20260926")
    assert slot.is_range

    class PerTable:
        def __init__(self):
            self.list_calls = 0
            self.probes = 0

        def partition_exists(self, table, key, value, *, is_cancelled=None):
            self.probes += 1
            return value == "20260925"

        def list_partitions(self, table, key, *, is_cancelled=None, deadline=0.0):
            self.list_calls += 1
            return ["20260925"]

    checker = PerTable()
    with pytest.raises(PartitionNotReady):
        resolve_partition_multi(
            slot, ["a", "b"], checker, fallback_days=1, is_cancelled=None
        )
    assert checker.list_calls == 2 and checker.probes == 0, "区间路径按清单核对，且不点查回退"


# ---------------------------------------------------------------------------
# 首轮日期修复：跨年整月注记按闰日最终端点核对；相对基准词逐字空白
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr",
    [
        "2023年12月到2月",
        "2023年12月到2024年2月",
        "2023年12月到2月（含2月）",
        "2023年12月到2月（含2024年2月）",
    ],
)
def test_跨年整月端点包含闰日且注记按最终端点核对(expr):
    """`2023年12月到2月` 的末段是 2024 年 2 月整月——闰日 02-29 必须在区间里。

    旧实现只把结束日 2023-02-28 加一年，得到 2024-02-28；`（含2月）` 再拿
    调整前的端点比对，于是一条正确注记被误判成冲突，最终窗口也少了 02-29。
    """
    slot = resolve_time(expr, today=date(2024, 3, 1))
    assert (slot.range_start, slot.range_end) == ("2023-12-01", "2024-02-29")
    assert slot.is_range
    assert "2024-02-29" in slot.note or not slot.note


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("上 一 个 月20日到本月25日", ("2026-08-20", "2026-09-25")),
        ("上 一 个 月20日到本 月25日", ("2026-08-20", "2026-09-25")),
        ("上 一 个 月", ("2026-08-01", "2026-08-31")),
    ],
)
def test_相对基准词逐字空白与连续写法等价(expr, expected):
    """「上 一 个 月」先合并内部空白再转中文数字。

    先转数字会把「一」变成 `1`（`上1个月`），`_RELATIVE_WORD_SPACE` 只合并
    汉字之间空白，于是端点前缀校验报「没读懂」，或更早的版本静默丢掉「本/上」
    按继承月份算——`上 一 个 月20日到本月25日` 查成 08-20 ~ **08-25**。
    """
    slot = resolve_time(expr, today=date(2026, 9, 26))
    if slot.is_range:
        assert (slot.range_start, slot.range_end) == expected
    else:
        # 单月：解析器把整月表示成 range + resolved=月末
        assert (slot.range_start, slot.range_end) == expected


@pytest.mark.parametrize(
    "expr",
    ["本，月25日", "上个月20日到本，月25日", "上 个 月20日到本、月25日"],
)
def test_标点拆开相对基准词要拒绝(expr):
    """`本，月25日` 不能静默把「本」丢掉、按月继承上一个端点。

    旧行为：`上个月20日到本，月25日` 查成 08-20 ~ **08-25**（月份整个换了），
    而界面上完全看不出来。请用户写成连续的「本月」「上个月」。
    """
    with pytest.raises(ValueError, match="没有读成完整的时间基准"):
        resolve_time(expr, today=date(2026, 9, 26))
