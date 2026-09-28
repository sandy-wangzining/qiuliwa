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

# ---------------------------------------------------------------------------
# 时间粒度：日 / 周 / 月 / 季 / 年
#
# 「按月汇总」「2026 年每个月」是最正常的取数需求之一，所以粒度是**代码的事**、
# 不需要每张卡片声明——它作用在分区列上，而分区列和格式卡片本来就声明了。
#
# 表达式只碰分区列，不引入别的字段：这样 WHERE 里的分区裁剪照常生效，
# 护栏的"分区字面量"检查也不会被绕过。四种写法都在生产库上真跑过
# （substr→202609 / substr→2026 / weekofyear→39 / quarter→3）。
# ---------------------------------------------------------------------------
_GRAIN_WORDS: tuple[tuple[str, str], ...] = (
    ("日", "day"),
    ("天", "day"),
    ("日报", "day"),
    ("周", "week"),
    ("星期", "week"),
    ("周度", "week"),
    ("周报", "week"),
    ("月份", "month"),
    ("月度", "month"),
    ("月报", "month"),
    ("月", "month"),
    ("季度", "quarter"),
    ("季报", "quarter"),
    ("季", "quarter"),
    ("年度", "year"),
    ("年份", "year"),
    ("年报", "year"),
    ("年", "year"),
)
_GRAIN_PREFIXES = ("按", "分", "每个", "每", "以")
_GRAIN_SUFFIXES = ("汇总", "拆分", "分组", "统计", "维度", "趋势", "拆", "看")

# 给人看的粒度名（进 prompt、进报错文案）
GRAIN_LABELS = {
    "day": "天",
    "week": "周",
    "month": "月",
    "quarter": "季度",
    "year": "年",
}


def normalize_time_grain(text: str) -> str:
    """把用户原话映射成粒度 key（day / week / month / quarter / year），不是粒度就返回空串。

    「按月汇总」「每月」「月份」「按天」都要命中；**「按产品」「按渠道」不能命中**——
    那是业务维度，归卡片管。
    """
    s = (text or "").strip().lower()
    for prefix in _GRAIN_PREFIXES:
        if s.startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix) :]
    for suffix in _GRAIN_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
    for word, grain in _GRAIN_WORDS:
        if s == word:
            return grain
    return ""


def time_grain_sql(grain: str, partition_key: str = "pt") -> tuple[str, str]:
    """时间粒度的 (SQL 表达式, 建议别名)。

    表达式由代码算好交给模型照抄，而不是让模型自由发挥——模型会写出
    `date_format`、`concat` 各种花样，还可能在 WHERE 里也套一层函数、把分区裁剪弄没。
    """
    key = partition_key or "pt"
    if grain == "day":
        return key, "stat_date"
    if grain == "week":
        return (
            (
                f"concat(substr({key}, 1, 4), '-W', "
                f"cast(weekofyear(to_date({key}, 'yyyymmdd')) as string))"
            ),
            "stat_week",
        )
    if grain == "month":
        return f"substr({key}, 1, 6)", "stat_month"
    if grain == "quarter":
        return (
            (
                f"concat(substr({key}, 1, 4), '-Q', "
                f"cast(quarter(to_date({key}, 'yyyymmdd')) as string))"
            ),
            "stat_quarter",
        )
    if grain == "year":
        return f"substr({key}, 1, 4)", "stat_year"
    raise ValueError(f"不认识的时间粒度：{grain}（可选 day / week / month / quarter / year）")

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
    (re.compile(r"^(上月|上个月)$"), "last_month"),
    (re.compile(r"^(本季度|本季|这个季度)$"), "this_quarter"),
    (re.compile(r"^(上季度|上季|上个季度)$"), "last_quarter"),
    (re.compile(r"^(今年|本年度)$"), "this_year"),
    (re.compile(r"^(去年|上一年|上一年度)$"), "last_year"),
]


class PartitionNotReady(RuntimeError):
    """分区未产出。明确失败，绝不降级成 0。"""


class PartitionCheckUnavailable(RuntimeError):
    """**查不出**分区状态（权限不够、网络不通、表名不对……）。

    和「分区没产出」必须分开：那个等一等就有了，这个等多久都没有。
    以前数据源把这类异常吞成 `return False`，于是三种完全不同的原因
    （AK 缺 list-partition 权限 / 网络抖动 / 表名写错）给用户的是**同一句话**
    "分区还没有数据，请稍后再试"——他会一直等一个永远不会来的数据，
    而真实原因只在服务端日志里。这一层就是为了让它说出来。
    """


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


def _quarter_start(day: date) -> date:
    return date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)


def _quarter_end(day: date) -> date:
    start = _quarter_start(day)
    next_quarter = date(start.year + (start.month + 2) // 12, (start.month + 2) % 12 + 1, 1)
    return next_quarter - timedelta(days=1)


def _period_slot(expr: str, start: date, end: date, today: date) -> TimeSlot:
    """周期区间（年 / 季 / 月 / 周）。

    **未结束的周期，末端截到昨天。** 数仓是 T-1，拿"今天"当末端必然查不到分区——
    以前"本月"就是这么写的，于是数据晚两天就直接报"数据未产出"，而它明明是有数据的
    （回退只退一天，兜不住两天的滞后）。
    """
    last = max(start, min(end, today - timedelta(days=1)))
    return TimeSlot(
        expr=expr,
        resolved=_iso(last),
        is_range=True,
        range_start=_iso(start),
        range_end=_iso(last),
    )


# ---------------------------------------------------------------------------
# 区间端点：一句话里的日期按顺序抓出来
#
# 「从 2026-09-01 到 2026-09-15」「20260901~20260915」「9月1日到15日」
# 「2026年1月到3月」都要认。**不去认分隔符**（"到""至""~""-""—"各人写法不同），
# 而是按顺序抓端点——第一个当起点、最后一个当终点，有没有分隔符都能工作。
# 端点本身可以是：一天 / 一个月 / 一年。
# ---------------------------------------------------------------------------
_DATE_TOKEN = re.compile(
    r"(?P<iso>\d{4}[-/.]\d{1,2}[-/.]\d{1,2})"
    r"|(?P<compact>\b\d{8}\b)"
    r"|(?P<cn_full>\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)"
    r"|(?P<cn_md>\d{1,2}\s*月\s*\d{1,2}\s*[日号])"
    r"|(?P<cn_ym>\d{4}\s*年\s*\d{1,2}\s*月)"
    r"|(?P<cn_y>\d{4}\s*年)"
    r"|(?P<cn_m>\d{1,2}\s*月)"
    r"|(?P<cn_d>\d{1,2}\s*[日号])"
)


def _parse_token(match: re.Match[str], today: date) -> tuple[date, date] | None:
    """一个端点 token → (起点, 终点)。一天的话两者相同；月/年则是整个周期。"""
    try:
        if match.group("iso"):
            year, month, day = re.split(r"[-/.]", match.group("iso"))
            single = date(int(year), int(month), int(day))
            return single, single
        if match.group("compact"):
            value = match.group("compact")
            single = date(int(value[:4]), int(value[4:6]), int(value[6:]))
            return single, single
        if match.group("cn_full"):
            nums = re.findall(r"\d+", match.group("cn_full"))
            single = date(int(nums[0]), int(nums[1]), int(nums[2]))
            return single, single
        if match.group("cn_md"):
            nums = re.findall(r"\d+", match.group("cn_md"))
            single = date(today.year, int(nums[0]), int(nums[1]))
            return single, single
        if match.group("cn_ym"):
            nums = re.findall(r"\d+", match.group("cn_ym"))
            return _month_bounds(date(int(nums[0]), int(nums[1]), 1))
        if match.group("cn_y"):
            year = int(match.group("cn_y")[:4])
            return date(year, 1, 1), date(year, 12, 31)
        if match.group("cn_m"):
            month = int(re.findall(r"\d+", match.group("cn_m"))[0])
            return _month_bounds(date(today.year, month, 1))
        if match.group("cn_d"):
            day = int(re.findall(r"\d+", match.group("cn_d"))[0])
            single = date(today.year, today.month, day)
            return single, single
    except ValueError:  # 2026-02-30 这种不存在的日期：当没写，交给上层报"没看懂"
        return None
    return None


def parse_range_endpoints(raw: str, today: date) -> list[tuple[date, date]]:
    """按出现顺序返回端点列表。空列表表示这句话里没有日期端点。"""
    found: list[tuple[date, date]] = []
    for match in _DATE_TOKEN.finditer(raw or ""):
        if match.group("cn_d") and found:
            # 「9月1日到15日」：第二个端点只写了"日"，沿用上一个端点的年月
            previous = found[-1][0]
            day = int(re.findall(r"\d+", match.group("cn_d"))[0])
            try:
                single = date(previous.year, previous.month, day)
            except ValueError:
                continue
            found.append((single, single))
            continue
        parsed = _parse_token(match, today)
        if parsed:
            found.append(parsed)
    return found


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

    # 先把日期端点抓出来（**任意区间都从这儿来**）：
    #   两个以上端点 → 区间（第一个当起点、最后一个当终点），"到/至/~/-"甚至没分隔符都认
    #   一个端点 → 是完整一天就是单日；是月/年就是那个周期
    endpoints = parse_range_endpoints(raw, today)
    if len(endpoints) >= 2:
        start, end = endpoints[0][0], endpoints[-1][1]
        if end < start:
            raise ValueError(
                f"时间区间「{raw}」的起点晚于终点（{_iso(start)} > {_iso(end)}），把顺序调一下"
            )
        # 显式区间不裁剪：用户写的就是他要的。末端没产出时由分区检查回退并明确告知
        return TimeSlot(
            expr=raw,
            resolved=_iso(end),
            is_range=True,
            range_start=_iso(start),
            range_end=_iso(end),
        )
    if len(endpoints) == 1:
        start, end = endpoints[0]
        if start == end:
            return TimeSlot(expr=raw, resolved=_iso(start))
        # 月 / 年这类"未结束的周期"末端取昨天，见 _period_slot
        return _period_slot(raw, start, end, today)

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
            return _period_slot(raw, today - timedelta(days=today.weekday()), today, today)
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
            start, end = _month_bounds(today)
            return _period_slot(raw, start, end, today)
        if kind == "this_quarter":
            return _period_slot(raw, _quarter_start(today), _quarter_end(today), today)
        if kind == "last_quarter":
            previous = _quarter_start(today) - timedelta(days=1)
            return _period_slot(raw, _quarter_start(previous), _quarter_end(previous), today)
        if kind == "this_year":
            return _period_slot(raw, date(today.year, 1, 1), date(today.year, 12, 31), today)
        if kind == "last_year":
            return _period_slot(
                raw, date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), today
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


# ---------------------------------------------------------------------------
# 对照组：归因要找"紧邻的等长前一期"
# ---------------------------------------------------------------------------

_PERIOD_WORDS: tuple[tuple[str, str], ...] = (
    (("周", "星期", "礼拜"), "week"),
    (("季",), "quarter"),
    (("月",), "month"),
    (("年",), "year"),
)


def _period_kind(slot: TimeSlot, start: date, end: date) -> str:
    """这个区间是哪种"期"？认不出来返回空串（当成显式区间处理）。

    **先认用户的原话**——「本月」和「本周」在"1 号恰好是周一"那天起点相同，
    光看日期分不出来，而 `TimeSlot.expr` 逐字保留了用户说的词。

    认不出来时才看日期形状，而且**只认恰好是完整一期的**：
    「2026-09-14到2026-09-16」的起点 9/14 恰好是周一，光看起点会被当成"本周被截断"，
    对照就算成了 9/7~9/9（上一周的头三天）——而用户要的是紧邻的等长三天 9/11~9/13。
    显式写出来的区间不该被日期形状劫持；反过来，用户真写了「8月1日到8月31日」，
    那就是一整个月，按上月比才是他要的。
    """
    expr = slot.expr or ""
    for words, kind in _PERIOD_WORDS:
        if any(word in expr for word in words):
            return kind
    period_start, period_end = _period_bounds(start, "year")
    if start == period_start and end == period_end:
        return "year"
    for kind in ("quarter", "month", "week"):
        candidate_start, candidate_end = _period_bounds(start, kind)
        if start == candidate_start and end == candidate_end:
            return kind
    return ""


def _period_bounds(day: date, kind: str) -> tuple[date, date]:
    """`kind` 这一类周期里，`day` 所在那一期的 (首日, 末日)。"""
    if kind == "year":
        return date(day.year, 1, 1), date(day.year, 12, 31)
    if kind == "quarter":
        return _quarter_start(day), _quarter_end(day)
    if kind == "month":
        return _month_bounds(day)
    return day - timedelta(days=day.weekday()), day + timedelta(days=6 - day.weekday())


#: 粒度的粗细排序，用来判"粒度是不是比区间本身更细"
_GRAIN_RANK = {"day": 0, "week": 1, "month": 2, "quarter": 3, "year": 4}


def last_sub_period(slot: TimeSlot, grain: str) -> TimeSlot | None:
    """区间里的**最后一个子期**（末端就取区间的末端，所以可能是截断的）。

    问「2026年为什么跌」时，用户要的是**这一年里的走势**（9月比8月怎么样），
    不是「2026 年前三季度 vs 2025 年前三季度」——后者是同比，另一件事。
    思语也是这么做的：它把整段数据交给模型，模型在**这一串里**找拐点、拿相邻期对比
    （看板那个例子里是 09-12 / 09-13 / 09-14 相邻三天）。

    `grain` 是上一轮看数据的粒度（「按月汇总」→ "month"）。

    **只在粒度比区间本身更细时才拆**：
    - 「2026年」+ 按月 → 拆（年里面按月看）✓
    - 「9月」+ 按月   → 不拆（它本身就是一期，对照就是上月）
    - 「近7天」      → 不拆（这是滚动窗口，窗口本身就是用户要的那一期；
                        拆成"最后一天 vs 前一天"会把用户问的 7 天丢掉）

    给不出粒度、或区间不是日历周期 → 返回 None，由调用方退回"整段 vs 前一段"。
    """
    if not grain or not (slot.is_range and slot.range_start and slot.range_end):
        return None
    try:
        start = date.fromisoformat(slot.range_start)
        end = date.fromisoformat(slot.range_end)
    except ValueError:
        return None
    # **只认原话里的周期词，不认日期形状**：「近7天」在"今天是周一"那天的起点
    # 恰好也是周一，形状判据会把它认成"本周"，于是把它拆成"最后一天 vs 前一天"——
    # 而用户问的是那 7 天。
    own = ""
    for words, kind in _PERIOD_WORDS:
        if any(word in (slot.expr or "") for word in words):
            own = kind
            break
    if not own or _GRAIN_RANK.get(grain, -1) >= _GRAIN_RANK.get(own, 99):
        return None
    # **expr 要描述它自己的粒度**，不能把外层的周期词带下来：
    # `previous_period` 是按原话认周期的，写成「（2026年 内最后一期）」的话
    # 它含「年」字，于是这一期又被当成"一年"，对照算成 8/7~8/31 而不是 8/1~8/25。
    label = GRAIN_LABELS.get(grain, grain)
    if grain == "day":
        return TimeSlot(expr=label, resolved=_iso(end))
    sub_start, _sub_end = _period_bounds(end, grain)
    sub_start = max(sub_start, start)
    if sub_start > end:
        return None
    return TimeSlot(
        expr=label,
        resolved=_iso(end),
        is_range=True,
        range_start=_iso(sub_start),
        range_end=_iso(end),
    )


def previous_period(slot: TimeSlot) -> TimeSlot | None:
    """紧邻的前一期——归因的对照组。认不出来（日期残缺）返回 None。

    **尽量等长，但月份长度本身就不同**：`_period_slot` 对未结束的周期会把末端截到
    昨天（数仓 T-1），所以今天（9/28）问「9月为什么跌」，当期是 9/1–9/27（27 天）。
    要是拿完整的 8 月（31 天）当对照，比出来的"跌幅"里有 4 天是日历造成的、
    不是业务造成的——所以对照也裁到 27 天。

    但**这是单向的**：当期比对照期长时（3 月 31 天对 2 月 28 天、Q2 91 天对 Q1 90 天），
    对照期不可能凭空多出几天，只能短着。这是日历事实，不是 bug——所以调用方
    **必须把两期的天数写进标签并说明**（`_partition_label` + `attribution.run` 的
    "两期长度不同"提示），让读的人和模型都知道差值里有一部分不是业务造成的。
    悄悄地把两期当成等长来比，才是这里真正危险的做法。

    三种形态：
    - 单日（只有 resolved）  → 前一天
    - 周期（月/季/年/周）    → 前推一期，再按当期已过天数裁剪
    - 显式区间（含「近7天」）→ 按长度等长位移（这种区间本就不对齐日历，见 resolve_time 注释）
    """
    if not slot.is_range:
        try:
            day = date.fromisoformat(slot.resolved)
        except ValueError:
            return None
        return TimeSlot(
            expr=f"（对照）{slot.expr}", resolved=_iso(day - timedelta(days=1))
        )

    try:
        start = date.fromisoformat(slot.range_start)
        end = date.fromisoformat(slot.range_end)
    except ValueError:
        return None
    if end < start:
        return None
    days = (end - start).days + 1

    kind = _period_kind(slot, start, end)
    if kind:
        period_start, period_end = _period_bounds(start, kind)
        # 「确实就是一期」才按期推。跨度校验不能少：「2026年1月到3月」的起点是 1 号、
        # 话里也有「月」，但那三个月不是"一个月"——按一期推会把对照算成 2025 年 12 月
        # 单月（31 天对 90 天），比出来的差值全是假的。
        if start == period_start and days <= (period_end - period_start).days + 1:
            prev_start, prev_end = _period_bounds(start - timedelta(days=1), kind)
            # 等长裁剪：当期过了几天，对照期就取几天（对照期比当期短时以它自己的末日为界，
            # 比如 3 月 31 天对 2 月，只能到 2/28）
            prev_end = min(prev_end, prev_start + timedelta(days=days - 1))
            return TimeSlot(
                expr=f"（对照）{slot.expr}",
                resolved=_iso(prev_end),
                is_range=True,
                range_start=_iso(prev_start),
                range_end=_iso(prev_end),
            )

    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    return TimeSlot(
        expr=f"（对照）{slot.expr}",
        resolved=_iso(prev_end),
        is_range=True,
        range_start=_iso(prev_start),
        range_end=_iso(prev_end),
    )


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
    # 起点只在"主表真有这个分区"时才要求其它表对齐。
    # 区间起点早于某张表的历史是正常的（「今年」在 fixture 上从 1 月起，而样例只有 9 月），
    # 那种情况不该报错——单表路径也只核对末端。**末端**必须每张表都有，
    # 因为"一边有数、一边没数"最容易发生在新数据刚产出的那一头。
    start_exists = checker.partition_exists(tables[0], partition_key, start)
    for table in tables[1:]:
        values = [end] if (start == end or not start_exists) else [start, end]
        for value in dict.fromkeys(values):
            if not checker.partition_exists(table, partition_key, value):
                raise PartitionNotReady(
                    f"{table} 的 {partition_key}={value} 分区还没有数据，"
                    f"而这个指标要在 {tables[0]} 和它之间做关联。"
                    f"两边分区对不齐时，算出来的是「一边有数、一边没数」的比率——"
                    f"看着像个正常数字，实际没有意义。请稍后再试，或指定更早的日期。"
                )
    return start, end, note
