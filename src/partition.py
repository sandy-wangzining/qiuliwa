"""[4] 时间换算与分区存在性检查。

这是最容易出错、后果最严重的环节：分区错了要么查不到数，要么烧钱扫全表。
它是纯日期计算，不需要 LLM。

两件事：
  1. 把"昨天""近 7 天""上月"解析成 yyyymmdd 分区字面量
  2. 提交前检查分区是否产出——T-1 的数据上午可能还没跑，**静默返回 0 是本系统最危险的失败方式**
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from src.models import TimeSlot

logger = logging.getLogger(__name__)

DEFAULT_PARTITION_FORMAT = "yyyymmdd"

# 数仓按 UTC+8 产出。服务器时区可能是 UTC，直接用 date.today() 会在临近午夜时
# 把"昨天"算错一天，而这种错很难被发现——查出来的数看着正常，只是早了一天。
# sitindw 的分区时区：除了投放表按北京时间，其余都是美东。
DEFAULT_TIMEZONE = "America/New_York"


def _default_zone() -> ZoneInfo:
    """默认时区。

    惰性取值 + 兜底：Windows 上 ZoneInfo("America/New_York") 需要 tzdata 这个包
    （Linux 有系统库、Windows 没有，只能靠 pip 的 tzdata，而它是 zoneinfo 的
    传递依赖、pyproject 里没声明）。放在模块级的话，缺包时**进程都起不来**，
    报错只有一行 `ZoneInfoNotFoundError`，看不出是缺依赖。
    """
    try:
        return ZoneInfo(DEFAULT_TIMEZONE)
    except Exception as e:  # noqa: BLE001
        logger.warning("拿不到时区 %s（%s），退回 UTC——日期边界可能差一天，建议装 tzdata", DEFAULT_TIMEZONE, e)
        return ZoneInfo("UTC")


def today_in(tz: str = "") -> date:
    """当前日期，按指定时区算。tz 为空时用默认时区。"""
    if not tz:
        return datetime.now(_default_zone()).date()
    try:
        zone = ZoneInfo(tz)
    except Exception as e:  # noqa: BLE001
        # 卡片里写了个不存在的时区名：退回默认，但**要留痕**——
        # 静默退回的话，日期边界差一天这种事查起来毫无线索
        logger.warning("卡片里的时区 %r 不认（%s），按默认时区 %s 算", tz, e, DEFAULT_TIMEZONE)
        zone = _default_zone()
    return datetime.now(zone).date()

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(今天|今日|当天|本日)$"), "today"),
    (re.compile(r"^(昨天|昨日)$"), "yesterday"),
    (re.compile(r"^前天$"), "day_before_yesterday"),
    (re.compile(r"^(近|最近|过去|前)\s*(\d+)\s*(天|日)$"), "last_n_days"),
    (re.compile(r"^本周$"), "this_week"),
    (re.compile(r"^上周$"), "last_week"),
    (re.compile(r"^(本月|这个月|当月)$"), "this_month"),
    (re.compile(r"^上月$"), "last_month"),
]


class PartitionNotReady(RuntimeError):
    """分区未产出。明确失败，绝不降级成 0。"""


class PartitionChecker(Protocol):
    """数据源实现它，用来判断某个分区的数据是否已经产出。"""

    def partition_exists(self, table: str, partition_key: str, value: str) -> bool: ...


_DATE_LITERAL = re.compile(r"'(\d{8})'")


def partition_start(partition_clause: str) -> str:
    """从 `pt = '20260925'` 或 `pt >= '..' AND pt <= '..'` 里取起始日期。

    区间取的是起始那天——跨天的区间本来就不适合按"当天"算的指标，
    取起始日至少是个确定的行为（DAU 卡片自己也声明了只能单天）。
    """
    match = _DATE_LITERAL.search(partition_clause or "")
    return match.group(1) if match else ""


def render_date_placeholders(filters: list[str], partition_value: str) -> list[str]:
    """把卡片过滤条件里的日期占位符换成真实日期。

    有的指标的条件跟分区是同一个日期，但**格式不一样**：分区是 `pt='20260925'`，
    而用户表里的 `last_visit_date` 是 `'2026-09-25'`。卡片里写死日期不行——明天就错了。
    所以支持占位：

        {date}         → 2026-09-25
        {date_compact} → 20260925

    换出来的字符串**原样进 prompt、也原样进护栏核对**，和写死的过滤条件走同一条路，
    不额外开一条"反正是代码填的就不用查了"的通道。
    """
    if not partition_value:
        return list(filters)
    dashed = f"{partition_value[:4]}-{partition_value[4:6]}-{partition_value[6:8]}"
    return [
        str(item).replace("{date}", dashed).replace("{date_compact}", partition_value)
        for item in filters
    ]


def render_card_filters(filters: list[str], partition_clause: str) -> list[str]:
    """渲染 + 取日期，一次做完——调用方（prompt 和护栏）要的总是同一个结果。"""
    return render_date_placeholders(filters, partition_start(partition_clause))


def render_reference_sql(sql: str, partition_clause: str) -> str:
    """把参考 SQL 里的分区占位符换成本次要查的条件。

    **必须换掉。** 卡片里写死日期的话，模型会照着抄一个过期日期——而那个日期
    恰好语法正确、恰好能跑通、恰好返回空结果，看起来就像"那天没数据"。
    支持两种写法：

        {partition} → pt = '20260925'（或区间条件，整段替换）
        {pt}        → 20260925（只要日期值）
    """
    value = partition_start(partition_clause)
    rendered = sql.replace("{partition}", partition_clause or "").replace("{pt}", value)
    # `{date}` / `{date_compact}` 也要换掉：它和 `{partition}` / `{pt}` 是两套占位符
    # （前者是"带横线的日期值"，给 last_visit_date 这类业务日期字段用），卡片两种都会写。
    # 只换前一套的话，prompt 里会留一个 `{date}` 字样的参考 SQL，模型照抄进 SQL，
    # 护栏判"缺少口径过滤"，白烧一次重试——而错误信息指向的是口径，不是占位符。
    return render_date_placeholders([rendered], value)[0]


def format_partition(day: date, fmt: str = DEFAULT_PARTITION_FORMAT) -> str:
    if fmt.lower() in ("yyyymmdd", "yyyy-mm-dd"):
        return day.strftime("%Y%m%d")
    return day.strftime("%Y%m%d")


def _month_bounds(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    next_month = (start + timedelta(days=32)).replace(day=1)
    return start, next_month - timedelta(days=1)


def resolve_time(expr: str, today: date | None = None, tz: str = "") -> TimeSlot:
    """把自然语言时间表达解析成具体日期。

    解析不了就抛错让上游反问用户——不猜时间，猜错的时间比缺时间更糟。

    tz 是这批数据所属数仓的时区，来自指标卡片的 partition.timezone。
    数仓里的表按哪个时区切分区是逐表定的，所以时区是卡片属性而不是全局配置。
    """
    today = today or today_in(tz)
    raw = (expr or "").strip()
    if not raw:
        # 没给时间：按数据产出的常识默认到昨天，并在输出里说明
        return TimeSlot(expr="（未指定，默认昨天）", resolved=_iso(today - timedelta(days=1)))

    # 绝对日期：2026-09-23 / 20260923 / 9月23日
    iso = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
    if iso:
        d = date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        return TimeSlot(expr=raw, resolved=_iso(d))
    compact = re.search(r"\b(\d{4})(\d{2})(\d{2})\b", raw)
    if compact:
        d = date(int(compact.group(1)), int(compact.group(2)), int(compact.group(3)))
        return TimeSlot(expr=raw, resolved=_iso(d))
    cn_date = re.search(r"(\d{1,2})月(\d{1,2})[日号]", raw)
    if cn_date:
        d = date(today.year, int(cn_date.group(1)), int(cn_date.group(2)))
        return TimeSlot(expr=raw, resolved=_iso(d))

    for pattern, kind in _PATTERNS:
        match = pattern.match(raw)
        if not match:
            continue
        if kind == "today":
            return TimeSlot(expr=raw, resolved=_iso(today))
        if kind == "yesterday":
            return TimeSlot(expr=raw, resolved=_iso(today - timedelta(days=1)))
        if kind == "day_before_yesterday":
            return TimeSlot(expr=raw, resolved=_iso(today - timedelta(days=2)))
        if kind == "last_n_days":
            n = max(1, int(match.group(2)))
            return TimeSlot(
                expr=raw,
                resolved=_iso(today - timedelta(days=1)),
                is_range=True,
                range_start=_iso(today - timedelta(days=n)),
                range_end=_iso(today - timedelta(days=1)),
            )
        if kind == "this_week":
            start = today - timedelta(days=today.weekday())
            return TimeSlot(
                expr=raw,
                resolved=_iso(today),
                is_range=True,
                range_start=_iso(start),
                range_end=_iso(today),
            )
        if kind == "last_week":
            this_start = today - timedelta(days=today.weekday())
            start = this_start - timedelta(days=7)
            return TimeSlot(
                expr=raw,
                resolved=_iso(start),
                is_range=True,
                range_start=_iso(start),
                range_end=_iso(this_start - timedelta(days=1)),
            )
        if kind == "this_month":
            start, _ = _month_bounds(today)
            return TimeSlot(
                expr=raw,
                resolved=_iso(today),
                is_range=True,
                range_start=_iso(start),
                range_end=_iso(today),
            )
        if kind == "last_month":
            first_of_this = today.replace(day=1)
            last_month_end = first_of_this - timedelta(days=1)
            start, _ = _month_bounds(last_month_end)
            return TimeSlot(
                expr=raw,
                resolved=_iso(last_month_end),
                is_range=True,
                range_start=_iso(start),
                range_end=_iso(last_month_end),
            )

    raise ValueError(
        f"没看懂时间「{expr}」。可以说：昨天、近 7 天、上周、上月，或具体日期 2026-09-23"
    )


def _iso(day: date) -> str:
    return day.strftime("%Y-%m-%d")


def to_partition_literals(slot: TimeSlot, fmt: str = DEFAULT_PARTITION_FORMAT) -> tuple[str, str]:
    """把 TimeSlot 转成 (起始分区值, 结束分区值)。单日时两者相同。"""
    if slot.is_range and slot.range_start and slot.range_end:
        start = date.fromisoformat(slot.range_start)
        end = date.fromisoformat(slot.range_end)
        return format_partition(start, fmt), format_partition(end, fmt)
    day = date.fromisoformat(slot.resolved)
    value = format_partition(day, fmt)
    return value, value


def resolve_partition_or_raise(
    slot: TimeSlot,
    table: str,
    checker: PartitionChecker,
    partition_key: str = "pt",
    fallback_days: int = 1,
) -> tuple[str, str, str]:
    """解析分区并检查是否已产出。返回 (起始, 结束, 给用户看的说明)。

    分区未产出时的处置顺序：
      1. 回退到更早的分区（默认回退 1 天 = T-2），并明确告知用户
      2. 回退也没数据 → 抛 PartitionNotReady，让上层如实说"数据未产出"

    **绝不返回空结果当 0**：用户看到"昨天 DAU 为 0"会以为业务出了问题，
    而实际只是分区没跑。宁可说"我查不到"。
    """
    start, end = to_partition_literals(slot, DEFAULT_PARTITION_FORMAT)

    def _single(value: str, note: str) -> tuple[str, str, str]:
        return value, value, note

    # `and not slot.is_range`：区间问法会**塌成一天**——"本周""本月"在周一/月初
    # 的 range_start 就等于 range_end。那种情况下回退到前一天，就是拿上周日/上月末
    # 的数回答"本周/本月"，而且提示里只说"回退了一天"，用户看不出跨了区间。
    # 区间问法一律走下面那条"只从末端往回缩、不越出起点"的路。
    if start == end and not slot.is_range:
        # 单日：向后找最近一个已产出的分区
        if checker.partition_exists(table, partition_key, end):
            return _single(end, "")
        for offset in range(1, max(0, fallback_days) + 1):
            candidate = format_partition(date.fromisoformat(slot.resolved) - timedelta(days=offset))
            if checker.partition_exists(table, partition_key, candidate):
                return _single(candidate, f"{end} 分区尚未产出，已回退到 {candidate}")
        raise PartitionNotReady(
            f"{table} 的 {partition_key}={end} 分区还没有数据，"
            f"通常是当天任务未跑完（{end} 的数据可能还没产出）。请稍后再试，或指定更早的日期。"
            f"注意：这不是 0，是查不到。"
        )

    # 区间：只从**末端**往回缩，起点保持不变。
    # 不能整体塌成一天——「本月」的末端必然是今天（永远未产出），
    # 塌缩会把 25 天的统计静默变成 1 天，而提示只说"回退了一天"，用户看不出区间被压缩了。
    if checker.partition_exists(table, partition_key, end):
        return start, end, ""

    end_day = date.fromisoformat(slot.range_end)
    for offset in range(1, max(0, fallback_days) + 1):
        candidate = format_partition(end_day - timedelta(days=offset))
        if candidate < start:
            break
        if checker.partition_exists(table, partition_key, candidate):
            return (
                start,
                candidate,
                f"{end} 分区尚未产出，统计区间已缩到 {start} ~ {candidate}",
            )

    raise PartitionNotReady(
        f"{table} 在 {start} ~ {end} 这个区间里没有可用分区（末端 {end} 尚未产出，"
        f"往前回退 {fallback_days} 天也没有）。请稍后再试，或指定更早的区间。"
        f"注意：这不是 0，是查不到。"
    )


def resolve_partition_multi(
    slot: TimeSlot,
    tables: list[str],
    checker: PartitionChecker,
    partition_key: str = "pt",
    fallback_days: int = 1,
) -> tuple[str, str, str]:
    """多表指标的分区解析：以第一张表为主，再确认每张分量表在同一个区间上都有数据。

    为什么要逐张确认：关联的两边分区不同步时，算出来的是「今天有数的分子
    比还没产出的分母」——结果是 null 或者一个被放大的比率，看着像个正常数字。
    求和类尤其危险：一边是 0，退款率直接变成 0%，而 0% 是个看起来完全合理的值。
    """
    if not tables:
        # 卡片没写分量表时，以前是 IndexError 直接穿透到最外层（用户看到"取数过程中出错"）。
        # 这是卡片配置问题，给一句能照着改的
        raise PartitionNotReady("这张多表指标卡片没写分量表（components[].table），先补卡片")

    start, end, note = resolve_partition_or_raise(
        slot, tables[0], checker, partition_key=partition_key, fallback_days=fallback_days
    )
    for table in tables[1:]:
        for value in dict.fromkeys([start, end]):
            if not checker.partition_exists(table, partition_key, value):
                raise PartitionNotReady(
                    f"{table} 的 {partition_key}={value} 分区还没有数据，"
                    f"而这个指标要在 {tables[0]} 和它之间做关联。"
                    f"两边分区对不齐时，算出来的是「一边有数、一边没数」的比率——"
                    f"看着像个正常数字，实际没有意义。请稍后再试，或指定更早的日期。"
                )
    return start, end, note
