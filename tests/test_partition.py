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
