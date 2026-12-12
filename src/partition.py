"""[4] 时间换算与分区存在性检查。

这是最容易出错、后果最严重的环节：分区错了要么查不到数，要么烧钱扫全表。
它是纯日期计算，不需要 LLM。

两件事：
  1. 把"昨天""近 7 天""上月"解析成 yyyymmdd 分区字面量
  2. 提交前检查分区是否产出——T-1 的数据上午可能还没跑，**静默返回 0 是本系统最危险的失败方式**
"""

from __future__ import annotations

import calendar
import logging
import re
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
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
    ("个月份", "month"),
    ("个月", "month"),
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
_GRAIN_PREFIXES = ("按", "分", "每个", "每", "以", "各")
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


def time_grain_sql(
    grain: str, partition_key: str = "pt", *, hourly: bool = False,
) -> tuple[str, str]:
    """时间粒度的 (SQL 表达式, 建议别名)。

    表达式由代码算好交给模型照抄，而不是让模型自由发挥——模型会写出
    `date_format`、`concat` 各种花样，还可能在 WHERE 里也套一层函数、把分区裁剪弄没。

    `hourly=True` 用于 pt=yyyyMMddHH 的埋点小时表：按天/周分组时先截到 8 位日，
    否则 `to_date(pt,'yyyymmdd')` 解析不了 10 位值，GROUP BY 也会变成按小时。
    """
    key = partition_key or "pt"
    day_key = f"substr({key}, 1, 8)" if hourly else key
    if grain == "day":
        return day_key, "stat_date"
    if grain == "week":
        # ISO 周的**年份**必须单独算，不能拿 `substr(pt,1,4)`（日历年）来拼：
        # `weekofyear` 给的是 ISO 周号，两者在跨年那一周会打架。`pt='20251229'`
        # 是个周一、属于 ISO **2026**-W01，按日历年拼出来却是 `2025-W1`——
        # 读的人以为是一年前那一周，`bucket_bounds` 也正是这么解析的
        # （于是那一期的"天数"跟着错一年）。
        day = f"to_date({day_key}, 'yyyymmdd')"
        iso_year = (
            f"case when weekofyear({day}) = 1 and month({day}) = 12 then year({day}) + 1 "
            f"when weekofyear({day}) >= 52 and month({day}) = 1 then year({day}) - 1 "
            f"else year({day}) end"
        )
        return (
            f"concat(cast({iso_year} as string), '-W', cast(weekofyear({day}) as string))",
            "stat_week",
        )
    if grain == "month":
        return f"substr({day_key}, 1, 6)", "stat_month"
    if grain == "quarter":
        return (
            (
                f"concat(substr({day_key}, 1, 4), '-Q', "
                f"cast(quarter(to_date({day_key}, 'yyyymmdd')) as string))"
            ),
            "stat_quarter",
        )
    if grain == "year":
        return f"substr({day_key}, 1, 4)", "stat_year"
    raise ValueError(f"不认识的时间粒度：{grain}（可选 day / week / month / quarter / year）")


def bucket_bounds(grain: str, label: object) -> tuple[date, date] | None:
    """粒度分桶的值（`time_grain_sql` 产出的那种字符串）→ 这一桶的 (首日, 末日)。

    反过来算它是为了**给每一期标天数**：按期分组时首尾两桶常常不完整——
    60 天窗口按周分，第一桶可能只有 3 天、最后一桶 5 天；拿 5 天比 7 天得出的
    "跌了三成"全是日历造成的，而材料里不写天数的话，模型无从知道。
    """
    text = str(label or "").strip()
    try:
        if grain == "day":
            day = date(int(text[:4]), int(text[4:6]), int(text[6:8]))
            return day, day
        if grain == "week":
            year, _, week = text.partition("-W")
            first = date.fromisocalendar(int(year), int(week), 1)
            return first, first + timedelta(days=6)
        if grain == "month":
            return _month_bounds(date(int(text[:4]), int(text[4:6]), 1))
        if grain == "quarter":
            year, _, quarter = text.partition("-Q")
            first = date(int(year), 3 * (int(quarter) - 1) + 1, 1)
            return _quarter_start(first), _quarter_end(first)
        if grain == "year":
            return date(int(text), 1, 1), date(int(text), 12, 31)
    except (ValueError, TypeError):
        return None
    return None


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
        logger.warning(
            "拿不到时区 %s（%s），退回 UTC——日期边界可能差一天，建议装 tzdata",
            DEFAULT_TIMEZONE,
            e,
        )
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
    (re.compile(r"^(近|最近|过去|往前数|前)\s*(\d+)\s*(天|日|周|星期|礼拜)$"), "last_n_days"),
    # 滚动自然月窗口。`_arabic_date_numbers` 会把「一个月」「两个月」「俩月」里的数字
    # 先转成 1 / 2 / 2，所以「最近一个月」「过去两个月」「往前数俩月」到这里都是
    # 「最近1个月」「过去2个月」「往前数2个月」。
    # **不收「前N月」**：「前2月」既可能指前两个自然月，也可能指前面的 2 月，
    # 交给日期端点按 2 月解析，不替用户猜成滚动月。
    (re.compile(r"^(近|最近|过去|往前数)\s*([+-]?)\s*(\d+)\s*(?:个)?\s*月$"), "last_n_months"),
    # 「半年 / 一年」是常见的单位说法：模型通常归一成「近6个月 / 近12个月」，但存量
    # 条件和直接传进来的原话也得认识，否则会退回"没看懂时间"。半年按 6 个滚动月算，
    # 「近N年」按 N×12 个滚动月算，和「近N个月」共用同一套短月钳位与 T-1 规则。
    (re.compile(r"^(近|最近|过去|往前数)\s*半年$"), "last_half_year"),
    (re.compile(r"^(近|最近|过去|往前数)\s*([+-]?)\s*(\d+)\s*年$"), "last_n_years"),
    (re.compile(r"^(本周|这周|本星期|这个星期|这星期|这礼拜)$"), "this_week"),
    (re.compile(r"^(上周|上星期|上个星期|上礼拜|上个礼拜)$"), "last_week"),
    (re.compile(r"^(本月|这个月|当月)$"), "this_month"),
    # 「上一个月」不是「上1个月」：`_arabic_date_numbers` 的 lookbehind 不会转换
    # 「上」后面的「一」，所以这里要单独收。
    (re.compile(r"^(上月|上个月|上一个月)$"), "last_month"),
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
    """数据源实现它，用来判断某个分区的数据是否已经产出。

    `list_partitions` 是**可选**能力：区间查询靠它一次性拿到表的分区清单，
    才能区分「请求起点早于表的历史」和「区间中间缺天」。只有 `partition_exists`
    的旧实现会退回逐点探测（单日仍然只探那几个点，成本不变）。
    """

    def partition_exists(
        self,
        table: str,
        partition_key: str,
        value: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool: ...

    def list_partitions(
        self,
        table: str,
        partition_key: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        deadline: float = 0.0,
    ) -> list[str] | None: ...


_DATE_LITERAL = re.compile(r"'(\d{8})'")


def partition_start(partition_clause: str) -> str:
    """从 `pt = '20260925'` 或 `pt >= '..' AND pt <= '..'` 里取起始日期。

    区间取的是起始那天。跨天的区间对 `{date}` 锚定的指标没有意义——取数层会直接
    拒绝（`_date_anchored_card`），所以这里实际只用于单天；保留取起始日只是给
    防御性路径一个确定的行为，不要拿它当"区间用第一天代替"的许可。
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
    """分区值一律是 8 位数字（`yyyyMMdd`）。

    `fmt` 留着只是为了让调用点不必改，但**只有一种合法取值**——别的取值已经被
    `PartitionSpec` 的校验器挡在卡片加载阶段了（见 `src/models.py` 里的说明：
    以前这里两个分支返回同一个东西，卡片写 `yyyy-MM-dd` 会静默查空）。
    """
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


def _period_slot(
    expr: str,
    start: date,
    end: date,
    today: date,
    previous: tuple[date, date] | None = None,
) -> TimeSlot:
    """周期区间（年 / 季 / 月 / 周）。

    **未结束的周期，末端截到昨天。** 数仓是 T-1，拿"今天"当末端必然查不到分区——
    以前"本月"就是这么写的，于是数据晚两天就直接报"数据未产出"，而它明明是有数据的
    （回退只退一天，兜不住两天的滞后）。

    **整个周期都还没产出时（周一问「本周」、月初问「本月」、1 月 1 日问「今年」），
    退回上一个完整周期。** 以前这里写的是 `max(start, min(end, today-1))`，那个
    `max` 在周期刚开始时会把末端**顶回 start**，于是区间塌成一天；而下游
    `resolve_partition_or_raise` 对区间问法只肯"从末端往回缩、不越出起点"，缩不动
    → 直接报"数据未产出"。可用户要的是**上一周 / 上个月**，不是一句"没数据"。

    `previous` 由调用方给：它知道自己是周还是月/季/年，而**各周期长度并不一样**
    （9 月 30 天、8 月 31 天），在这里按天数硬推会推错月份边界。
    """
    last = min(end, today - timedelta(days=1))
    note = ""
    if last < start:
        if previous is None:
            # 调用方没给上一个周期（比如显式区间「2027年1月到3月」）：保持老行为，
            # 交给下游的"未产出"路径，至少不会给出一个错的区间
            last = start
        else:
            start, last = previous
            # **替换了就要说出来。** 不说的话：图表标题会写"今年"而数据是去年，
            # 正文里唯一的线索是那串分区字面量——等于让用户自己去比对日期。
            note = (
                f"「{expr}」目前还没有已产出的分区，查的是**上一个完整周期**"
                f"（{_iso(start)} ~ {_iso(last)}）"
            )
    return TimeSlot(
        expr=expr,
        resolved=_iso(last),
        note=note,
        is_range=True,
        range_start=_iso(start),
        range_end=_iso(last),
    )


def _rolling_month_slot(raw: str, months: int, today: date) -> TimeSlot:
    """滚动自然月窗口：基准日往前 N 个自然月的同日 ~ 昨天。

    目标月没有这一天时取月末（3 月 31 日往前一个月是 2 月 28/29 日），不能溢出到
    3 月——那会让区间悄悄缩一天。N 必须是正整数：0 和负数直接报错，不悄悄改成 1。
    """
    if months <= 0:
        raise ValueError(f"时间「{raw}」的滚动月数必须是正整数，收到 {months}")
    total = today.year * 12 + today.month - 1 - months
    year, month = divmod(total, 12)
    month += 1
    if year < 1:
        raise ValueError(f"时间「{raw}」往前推 {months} 个月会早于 1 年，无法计算")
    start = date(year, month, min(today.day, calendar.monthrange(year, month)[1]))
    # 窗口末端和「本月 / 本周」一样截到昨天（数仓 T-1），复用同一套规则。
    return _period_slot(raw, start, today, today)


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
    # 8 位紧凑日期按**字母数字边界**判断，不能用 `\b`：中文是 `\w`，`20260912到`
    # 里「2」和「到」之间没有单词边界，整句会一个端点都抓不到。
    r"|(?<![0-9A-Za-z_])(?P<compact>\d{8})(?![0-9A-Za-z_])"
    r"|(?P<cn_full>\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)"
    r"|(?P<cn_md>\d{1,2}\s*月\s*\d{1,2}\s*[日号])"
    r"|(?P<cn_ym>\d{4}\s*年\s*\d{1,2}\s*月)"
    r"|(?P<cn_y>\d{4}\s*年)"
    r"|(?P<cn_m>\d{1,2}\s*月)"
    r"|(?P<cn_d>\d{1,2}\s*[日号])"
)

#: 区间连接词。**不含 `-`**：ISO 日期本身带横线，把它当连接词会把单日误判成区间。
#: 「从 / 自」也算：`从3月`、`自2026-09-01` 都是开口区间，只有一个端点时不能当单月/单日。
#: 句末的横线是**残缺区间**（「9月1日-」）：9 月 1 日本身可以带横线，但横线之后
#: 什么都没有时不能当成一天静默查下去。全角横线 `－`（U+FF0D）同理——中文输入法
#: 下很常见，漏掉它「9月1日－」会被当成单日 09-01 静默执行。
_RANGE_MARKERS = re.compile(r"[到至~～—–－−]|从|自|[-–—－−]\s*$")

#: 同上，但 ASCII 横线**不在句末也要认**：只认句末横线的话，
#: `9月1日-【`（横线后还有没认出来的字符）会滑成 09-01 单日静默执行。
#: 调用方只在「最后一个端点之后」的尾巴上使用，避免把 ISO 日期自身的横线当区间。
_RANGE_MARKER_TAIL = re.compile(r"[到至~～—–－−\-]|从|自")

#: 开口后缀：「9月1日以来 / 9月1日起 / 9月1日开始 / 9月1日至今」= 起点到昨天（T-1）。
#: 这是**有确定语义**的写法，不是缺一端：另一端就是「已产出的最后一天」。
_OPEN_SUFFIX = re.compile(r"(以来|起|开始|至今)$")

#: 句尾有开口词、但后面还跟了没认出来的字符（`9月1日以来【`）。这时不能按
#: 「单日」静默执行——用户明确表达了开口区间，只是句子没被完整读懂。
_OPEN_SUFFIX_ANY = re.compile(r"(以来|至今|开始|起)")

#: 只有上界、没有起点：「截止 / 截止到 / 截至 / 截止日期 + 日期」「日期 + 前 / 之前 / 止 / 为止 / 截止」。
#: 这不是可猜的「缺一端」区间——起点没有任何语义默认值（默认成月初/30 天都会
#: 静默换窗口），只能请用户补起点。前缀与日期之间允许半角/全角冒号（`截止：9月25日`），
#: 也允许常见的日期标签与系词（`截止日期是9月25日`、`截止日为9月25日`、`截止时间为9月25日`）；
#: 端点后允许先带一个中英文括号的 `(含)` / `(不含)` / `(含当日)` / `(含9月25日)`、
#: 再带可选的「及」，最后跟上界词（`9月25日（含）前`、`9月25日(不含当日)之前`、
#: `9月25日及以前`）。`前` 只认紧跟在唯一端点之后的写法；「前2月」由既有语义
#: 先行处理，不受影响。
_UPPER_BOUND_PREFIX = re.compile(
    r"(?:截止|截至)\s*(?:日期|日|时间|到)?\s*(?:为|是|在|于)?\s*[:：]?\s*$"
)
_UPPER_BOUND_SUFFIX = re.compile(
    r"^\s*(?:[（(]\s*(?:不\s*)?含\s*[）)])?\s*(?:及\s*)?"
    # `前后` 是「大约」的意思，不是上界；只有单独的「前」才归到上界。
    r"(?:之\s*前|以前|前(?!后)|为止|为\s*止|为截止|截止|止)"
)

#: 括号注记：中英文括号的内容都先整体隔离，再判断能不能当**对端点的说明**。
#: 以前只遮含「含」字的括号，于是「除外9月20日」和未闭合括号里的日期会被
#: `_DATE_TOKEN` 当成第二个端点——`9月1日到9月25日（除外9月20日）` 会静默
#: 查成 09-01 ~ 09-20（既查了被排除的那天，又漏了 09-21 ~ 09-25）。
_BRACKET_SPAN = re.compile(r"[（(][^（）()]*[）)]")

#: 双端区间两个端点之间必须有的连接词。只认明确表达「从这里到那里」的字形：
#: 两个日期光挨在一起（`9月1日 9月25日`）不是区间语法，不能替用户猜。
_RANGE_CONNECTIVE = re.compile(r"[到至~～—–－−-]")

#: 相对数量句式。先于日期端点识别，拦住「近-2日」「近1.5月」「过去一月半」这类
#: 数量本身非法的写法——否则 `_DATE_TOKEN` 会把里面的「2日 / 5月 / 1月」当成
#: 某一天或某个月，静默查成完全不同的日期。
#: **数量符号要认排版变体**：Unicode 减号 `−`（U+2212）、全角连字符 `－`（U+FF0D）、
#: 全角加号 `＋`（U+FF0B）与全角小数点 `．`（U+FF0E）在自然语言输入里很常见，
#: 只认 ASCII 的话它们会绕过校验、被日期端点读成别的日期。
#: 小数允许省略整数位（`.5月`）——那仍是一个非整数数量，必须拒绝，
#: 不能因为它不以数字开头就落到日期端点、被读成「5 月」。
_RELATIVE_QUANTITY = re.compile(
    r"^(近|最近|过去|前)\s*([+\-−－–—＋]?\s*(?:\d+(?:[.．]\d+)?|[.．]\d+))\s*"
    r"(个月|月|天|日|周|星期|礼拜|年)"
)

#: 明确写成「相对数量窗口」的开头。`_PATTERNS` 整句匹配失败、但句子确实以
#: 「近 / 最近 / 过去 + 数量 + 单位」开头时，后面的日期端点会把「2月」「7日」
#: 当成日历日期——查成和用户所说完全无关的区间，数字与扫描量都悄悄跑偏。
#: 这种形态「要么完整读懂，要么报错」，不回落到端点。
#: **不含「前」**：「前2月」是既有写法，按 2 月解析（见 `_PATTERNS` 的说明），
#: 这里的兜底不能顺手改变它的语义。
_RELATIVE_WINDOW_PREFIX = re.compile(
    r"^(近|最近|过去|往前数)\s*(?:半年|[+\-−－–—＋]?\s*(?:\d+(?:[.．]\d+)?|[.．]\d+)\s*"
    r"(?:个月|月|天|日|周|星期|礼拜|年))"
)


def _tail_after_last_endpoint(text: str) -> str:
    """最后一个日期端点之后的文本；没有端点时返回全文。"""
    last_end = 0
    for match in _DATE_TOKEN.finditer(text):
        last_end = match.end()
    return text[last_end:]


def _isolate_brackets(expr: str, text: str) -> tuple[str, list[re.Match[str]]]:
    """把中英文括号的内容**先整体隔离**：等长空格遮掉，并检查括号是否闭合。

    隔离之后，括号里的日期不再参与端点计数；内容能不能接受由 `_check_brackets`
    按端点语义判断（`（含9月25日）` 可以是注记，`（除外9月20日）` 不行）。

    未闭合或嵌套的括号直接报错：不能让「9月1日到9月25日（9月20日」里的
    9月20日冒充区间终点——那会静默缩成 09-01 ~ 09-20。
    """
    spans = list(_BRACKET_SPAN.finditer(text))
    masked = _BRACKET_SPAN.sub(lambda match: " " * len(match.group(0)), text)
    if re.search(r"[（）()]", masked):
        raise ValueError(
            f"时间「{expr}」的括号没有闭合或嵌套，没能完整读懂；"
            f"请写出实际要包含的起止日期（如 2026-09-01 到 2026-09-25）"
        )
    return masked, spans


def _parse_token(
    match: re.Match[str], today: date, prev: date | None = None
) -> tuple[date, date] | None:
    """一个端点 token → (起点, 终点)。一天的话两者相同；月/年则是整个周期。

    `prev` 是**上一个已经解析出来的端点**（这个 token 前面还有端点时才有）。
    **不带年份的写法一律继承上一个端点的年份**——「2026年1月到3月」里的「3月」
    指的是 2026 年 3 月，不是今天所在的年份。以前只有"日"这一种做了继承，
    于是「2026年1月到3月」在 2027 年问会变成 2026-01 ~ 2027-03：
    **区间被静默拉长一年**（数字错），而且扫描量按区间线性放大——这个项目把
    "分区写宽"明确列为成本事故。today 早于端点年份时还会反过来抛
    "起点晚于终点"，把一条合法请求判成看不懂。
    """
    # 不带年的写法继承上一个端点的年；没有上一个端点才回退到 `today`——
    # 而 `today` 这里是**基准日**（`_relative_base` 已把「去年 / 上个月」这类
    # 相对词折算进去），不是字面上的"今天"。见 `_relative_base` 的说明。
    year_hint = prev.year if prev else today.year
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
            single = date(year_hint, int(nums[0]), int(nums[1]))
            return single, single
        if match.group("cn_ym"):
            nums = re.findall(r"\d+", match.group("cn_ym"))
            return _month_bounds(date(int(nums[0]), int(nums[1]), 1))
        if match.group("cn_y"):
            year = int(match.group("cn_y")[:4])
            return date(year, 1, 1), date(year, 12, 31)
        if match.group("cn_m"):
            month = int(re.findall(r"\d+", match.group("cn_m"))[0])
            return _month_bounds(date(year_hint, month, 1))
        if match.group("cn_d"):
            # 「9月1日到15日」的第二个端点：年月都沿用上一个端点
            day = int(re.findall(r"\d+", match.group("cn_d"))[0])
            single = date(prev.year, prev.month, day) if prev else date(today.year, today.month, day)
            return single, single
    except ValueError:  # 2026-02-30 这种不存在的日期：当没写，交给上层报"没看懂"
        return None
    return None


def _endpoint_year_is_inherited(raw: str, today: date) -> bool:
    """末段的年份是不是**继承来的**（没写年、也没带相对词）——只有那种才允许推次年。

    两种"有年份来源"的写法都不算继承：
      - 端点自己写了年（`2025年12月`）；
      - 端点那一段带了相对词（`到上月3日` 的「上月」就是年份信息）。

    第二种是踩过的：`9月15日到上月3日` 里末段是 2026-08-03，早于起点，本来是**写反了**
    该报错；把它当"没写年份"去 +1 年，会静默放宽成 2026-09-15 ~ **2027**-08-03
    （322 天），还附一句假的"末段没写年份"。
    """
    matches = list(_DATE_TOKEN.finditer(raw or ""))
    if not matches:
        return False
    last = matches[-1]
    if any(last.group(name) for name in ("iso", "compact", "cn_full", "cn_ym", "cn_y")):
        return False
    # 末段那一段（上一个端点之后、这个端点之前）里有相对词 → 年份是它给的，不是继承
    previous_end = matches[-2].end() if len(matches) >= 2 else 0
    return _relative_base(raw[previous_end : last.start()], today) is None


def _plus_one_year(value: date) -> date:
    """加一年；`2月29日` 落到次年时退到 `2月28日`（那一天不存在，而整段的意思不变）。"""
    try:
        return value.replace(year=value.year + 1)
    except ValueError:
        return value.replace(year=value.year + 1, day=28)


#: 自动推断"跨到次年"时允许的**最大跨月数**（`13 - 起点月 + 终点月`）。超过就不推了，
#: 要求写明年份。
#:
#: 为什么要有它：跨年那条规则本意是兼容「12月到2月」这类正常写法，但它分不出"跨年"
#: 和"把顺序写反了"——而代价不对称：一旦是笔误，「12月到11月」会被读成**近 12 个月**，
#: 扫描量按区间线性放大，正是这个项目别处极力避免的成本事故形态。
#:
#: **判据用"跨几个月"，不用"多少天"。** 按天数卡会留下一个用户看不见的悬崖：
#: `11月到1月`（91 天）和 `12月到2月`（89 天）**都是三个月的跨年窗口**，却一个要补
#: 年份、一个自动过。按跨月数算，`12→2` 与 `11→1` 都是 3 个月（都放行），
#: `12→11` 与 `2→1` 都是 12 个月（都报错）。3 个月正好装得下"跨元旦的季度"，
#: 装不下"少写一年"的笔误——超过就如实报错、让用户把年份写全，**不猜**。
_MAX_INFERRED_MONTHS = 3


#: 相对时间词 → (年偏移, 月偏移)。用于给**不带年份的端点**定基准。
#: 顺序在这里**不表示优先级**（取值看文本位置，同一位置取更长的词）——留着按词长
#: 降序只是便于人读（`上一年` ⊂ `上一年度`）。
_RELATIVE_BASES: tuple[tuple[str, int, int], ...] = (
    ("上一年度", -1, 0),
    ("上一年", -1, 0),
    ("上一个月", 0, -1),
    ("上个月", 0, -1),
    ("这个月", 0, 0),
    ("本年度", 0, 0),
    ("前年", -2, 0),
    ("去年", -1, 0),
    ("今年", 0, 0),
    ("上月", 0, -1),
    ("本月", 0, 0),
    ("当月", 0, 0),
)

#: 相对基准词内部被空格拆开（`本 月`、`去 年`、`上 个 月`）时，按同一个别名识别。
#: **必须和语法校验共用这一份识别结果**：`_strip_time_noise` 会剥掉空格，于是
#: `上个月20日到本 月25日` 的连接段校验通过，但端点解析原先读原文、认不出「本月」，
#: 末段静默继承上个月的月份（08-25 而不是 09-25）。只合并**汉字之间**的空白，
#: 日期数字与汉字之间的空白不在这里处理（那由 `_DATE_TOKEN` 自己允许）。
_RELATIVE_WORD_SPACE = re.compile(r"(?<=[一-鿿])\s+(?=[一-鿿])")


def _relative_base(raw: str, today: date) -> date | None:
    """`raw` 里有「去年 / 上个月」这类相对时间词时，算出**基准日**用作兜底。

    调用方要**逐端点**传自己那一段（见 `parse_range_endpoints`）：只算一个全局基准
    的话，`去年6月到今年12月` 会拿"去年"当两个端点的基准，第二个端点静默差一整年。

    为什么需要它：不带年份的端点（`上个月7日` 的「7日」、`去年12月` 的「12月」）
    原先一律回退到 `today`，于是

        上个月的1号   → 查的是**本月** 1 号
        上月7日       → 查的是**本月** 7 号
        去年12月31日  → 查的是**今年** 12 月 31 日
        上一年3月5日  → 查的是**今年** 3 月 5 日

    —— 差一个月、甚至差一年，而界面上完全看不出来：那一问的 SQL、口径、图表
    全都正常，**只有分区字面量**能看出查的是哪天。和「近7日」被读成当月 7 号
    是同一类"静默错日期"。

    **这里不是猜**：`去年` 本身就是用户给出的年份信息、`上个月` 就是月份信息，
    按它算出来是确定的（`去年12月31日` 只可能是 2025-12-31）。
    **这一段里没有相对词时返回 `None`**（调用方自己决定回退到什么）——区分的必要见
    `parse_range_endpoints`：有相对词的那一段要以它为准、不能再继承上一个端点。

    **`today` 始终是那个"锚点日"，偏移只作用在它身上**：逐端点调用时传的是同一个
    `today`。把已经偏移过的基准当 `today` 会**叠两次偏移**（`上月7日` 变成上上个月
    7 号，静默差一个月）。

    返回值的"日"统一取 1 号：调用方只用它的**年/月**（`cn_d` 的日来自 token 本身），
    而 `date()` 要求日是合法的——取 1 号最稳，不会因为"3 月 31 日往回一个月"炸掉。

    词内部的空格先按别名合并一次（`本 月` → `本月`）：语法校验 `_range_gap_ok`
    本来就会剥掉空白，若这里继续读原文，就会出现"校验通过、日期按另一个基准算"
    的静默错数（见 `_RELATIVE_WORD_SPACE` 的说明）。
    """
    text = _RELATIVE_WORD_SPACE.sub("", raw or "")
    # **取文本里最靠左的那个相对词**（同一位置并列时取更长的词，`上一年度` 优先于
    # `上一年`）。按词表顺序取第一个命中的话，`今年和去年12月` 会拿"去年"当基准——
    # 而"今年"在文本里更靠前；同一个位置的相对词有时被用、有时被丢，用户看不出来。
    hits = [
        (text.find(word), -len(word), year_offset, month_offset)
        for word, year_offset, month_offset in _RELATIVE_BASES
        if word in text
    ]
    if not hits:
        return None
    _, _, year_offset, month_offset = min(hits)
    total = (today.year + year_offset) * 12 + (today.month - 1) + month_offset
    year, month = divmod(total, 12)
    return date(year, month + 1, 1)


def parse_range_endpoints(raw: str, today: date) -> list[tuple[date, date]]:
    """按出现顺序返回端点列表。空列表表示这句话里没有日期端点。

    **只继承，不在这里推断跨年**：不带年的端点一律继承上一个端点的年（见
    `_parse_token`），跨年那一步（「12月到2月」的末段要落到次年）在 `resolve_time`
    里按"末段月份 < 起点月份"这个**窄条件**处理——见那里的说明。
    """
    found: list[tuple[date, date]] = []
    # **基准日**：句子里有「去年 / 上个月」时把它折算进去，再拿去补不带年份的端点。
    # 不折算的话「上个月的1号」会查成本月 1 号、「去年12月31日」会查成本年——静默错日期。
    base = _relative_base(raw, today) or today
    cursor = 0
    for match in _DATE_TOKEN.finditer(raw or ""):
        # **每个端点各归各段里的相对词**：`去年6月到今年12月` 里「6月」的基准是去年、
        # 「12月」的基准是今年；`上个月1号到本月1号` 同理。只用一个全局基准（第一个
        # 相对词）的话，第二个端点会静默差一整年——2025-06 ~ **2025**-12，而用户问的
        # 是到今年 12 月。
        segment = _relative_base(raw[cursor : match.start()], today)
        cursor = match.end()
        if segment is not None:
            # 这一段自己写了相对词（"今年12月"、"本月1号"）——那**就是**它要的年份/月份，
            # 比"继承上一个端点"更权威，所以不传 `prev`（否则 `cn_m` / `cn_d` 会沿用
            # 上一个端点的年月，把 `到本月1号` 读成上个月 1 号）。
            parsed = _parse_token(match, segment, prev=None)
        else:
            # 没有相对词：把上一个端点传进去，让**所有不带年的写法**（「3月」「15日」
            # 「3月15日」）继承它的年份（见 `_parse_token` 的说明）
            parsed = _parse_token(match, base, prev=found[-1][0] if found else None)
        if parsed is None:
            # **看起来像日期却算不出来时不能静默丢掉**（`2月29日` 落在非闰年、`2月30日`、
            # `13月`）：丢掉一个端点会让区间**少一截或者换一个端点当终点**——
            # 「2025年12月到2月29日」曾静默变成"只查 12 月"（数字偏小、界面毫无异常），
            # 「2026年13月到2月」会拿第二个端点当起点。宁可说没看懂，让用户换一种写法。
            #
            # 建议要分两种情况给，否则会自相矛盾：`2026年2月29日` 年份已经写明了，
            # 再说"写明是哪一年"就是废话；而不带年份的 `2月29日` 恰恰是**继承来的年份**
            # 不是闰年，写明哪一年就能用。
            # 两句话都保留"不是一个有效日期"这个稳定说法（既有测试按它匹配）。
            token = match.group(0).strip()
            has_year = any(
                match.group(name) for name in ("iso", "compact", "cn_full", "cn_ym", "cn_y")
            )
            hint = "这一天在那一年里不存在（2 月只有 28 天、闰年才 29 天；4/6/9/11 月没有 31 日）"
            # **"写明是哪一年就能用"只对闰日成立**：`2月29日` 换个闰年就有了，
            # 而 `2月30日` / `13月` / `32日` 哪一年都没有——对它们说"写明哪一年"是白搭。
            nums = [int(n) for n in re.findall(r"\d+", token)]
            only_missing_in_that_year = False
            if len(nums) >= 2:
                try:
                    date(2024, nums[-2], nums[-1])  # 2024 是闰年：能构造出来说明只是那一年没有
                    only_missing_in_that_year = True
                except ValueError:
                    only_missing_in_that_year = False
            if has_year or not only_missing_in_that_year:
                raise ValueError(f"时间「{token}」不是一个有效日期——{hint}。请换一个日期")
            raise ValueError(
                f"时间「{token}」不是一个有效日期——按继承来的年份算不出来，{hint}。"
                f"写明是哪一年（或者换一个闰年日期）就能用"
            )
        found.append(parsed)
    return found


def _match_relative(raw: str, today: date) -> TimeSlot | None:
    """「相对时间」词表：昨天 / 本周 / 近 N 天 / 上月 / 今天今年……匹配不上返回 None。

    **必须在 `parse_range_endpoints` 之前试**（见 `resolve_time` 里的顺序说明）：
    `近N日` 的「N日」会被 `_DATE_TOKEN` 的裸 `cn_d` 当成日期端点抢走，
    于是「近7日」被读成"当月 7 号"一天——数字偏小，而扫描量同步偏小，
    成本门控抓不到，界面上毫无异常。

    这些正则都是 `^...$` **全串**锚定：区间写法（含"到/~/至"或两端日期）一条都匹配不上，
    所以放在端点解析之前不会抢走任何区间。
    """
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
            n = int(match.group(2))
            if n <= 0:
                # 和「近0个月」保持一致：无效数量就报错，不能把「近0天」悄悄改成 1 天。
                raise ValueError(f"时间「{raw}」的滚动天数必须是正整数，收到 {n}")
            if match.group(3) in ("周", "星期", "礼拜"):
                n *= 7
            return TimeSlot(
                expr=raw,
                resolved=_iso(today - timedelta(days=1)),
                is_range=True,
                range_start=_iso(today - timedelta(days=n)),
                range_end=_iso(today - timedelta(days=1)),
            )
        if kind == "last_n_months":
            return _rolling_month_slot(raw, int(match.group(2) + match.group(3)), today)
        if kind == "last_half_year":
            return _rolling_month_slot(raw, 6, today)
        if kind == "last_n_years":
            years = int(match.group(2) + match.group(3))
            if years <= 0:
                raise ValueError(f"时间「{raw}」的滚动年数必须是正整数，收到 {years}")
            return _rolling_month_slot(raw, years * 12, today)
        if kind == "this_week":
            this_start = today - timedelta(days=today.weekday())
            return _period_slot(
                raw,
                this_start,
                today,
                today,
                previous=(this_start - timedelta(days=7), this_start - timedelta(days=1)),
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
            start, end = _month_bounds(today)
            return _period_slot(
                raw, start, end, today, previous=_month_bounds(start - timedelta(days=1))
            )
        if kind == "this_quarter":
            q_start = _quarter_start(today)
            prev_end = q_start - timedelta(days=1)
            return _period_slot(
                raw,
                q_start,
                _quarter_end(today),
                today,
                previous=(_quarter_start(prev_end), _quarter_end(prev_end)),
            )
        if kind == "last_quarter":
            previous = _quarter_start(today) - timedelta(days=1)
            return _period_slot(raw, _quarter_start(previous), _quarter_end(previous), today)
        if kind == "this_year":
            return _period_slot(
                raw,
                date(today.year, 1, 1),
                date(today.year, 12, 31),
                today,
                previous=(date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)),
            )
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
    return None


def _arabic_date_numbers(text: str) -> str:
    # **相对基准词内部的空白先合并**（`上 一 个 月` → `上一个月`）。
    # 必须在中文数字转换之前做：先转换会把「一」变成 `1`，而
    # `_RELATIVE_WORD_SPACE` 只合并汉字之间的空白，`上1个月` 再也匹配不上
    # 「上一个月」——端点前缀校验于是报「没读懂」，而更早的版本会静默丢掉
    # 「本/上」按继承月份算（`上 一 个 月20日到本月25日` 查成 08-20 ~ 08-25）。
    text = _RELATIVE_WORD_SPACE.sub("", text or "")
    # 「俩」也是「两个」的口语写法（`往前数俩月`）：不映射的话，中文数字转换会
    # 漏掉它，相对窗口正则匹配不上，用户会看到"没看懂时间"。
    digits = dict(zip("零〇一二两俩三四五六七八九", "0012223456789", strict=True))

    def convert(match: re.Match[str]) -> str:
        number = match.group(1)
        if "十" in number:
            tens, _, units = number.partition("十")
            if len(tens) > 1 or len(units) > 1 or "十" in units:
                raise ValueError(f"没看懂中文日期数字「{number}」，请用阿拉伯数字填写日期")
            return str(int(digits[tens] if tens else "1") * 10 + int(digits[units] if units else "0"))
        return "".join(digits[char] for char in number)

    # `个月` 也要单独列一项：正则的 `月` 匹配不到「一个月」里的「一」（中间隔着
    # 「个」），漏了它「最近一个月」就到不了 `last_n_months`，用户仍会看到"没看懂时间"。
    # 数字和单位之间的空格同样要认（「近 一 个月」），否则口语写法会在归一化这一步漏掉。
    return re.sub(
        r"(?<![上下])([零〇一二两俩三四五六七八九十]+)(?=\s*(?:年|个\s*月|月|日|号|天|周|星期|礼拜))",
        convert,
        text,
    )


#: 相对基准词被标点拆开（`本，月`、`上、个 月`）时**不能静默当普通日期**。
#: 端点解析只会认出后面的「月25日」，月份于是继承上一个端点——`上个月20日到本，月25日`
#: 会查成 08-20 ~ **08-25**，月份整个换了而界面上看不出来。这里请用户写连续写法。
_SPLIT_RELATIVE_BASE = re.compile(
    r"(?:本|上|下|去|今|明|当|这)\s*[，,。．.；;：:、]\s*(?:个\s*)?(?:月|年|周|季|日)"
)


def _reject_split_relative_base(raw: str) -> None:
    match = _SPLIT_RELATIVE_BASE.search(raw or "")
    if match:
        raise ValueError(
            f"时间「{raw}」里的「{match.group(0)}」没有读成完整的时间基准；"
            f"请写成「本月」「上个月」这样连续的写法，或直接写明确的日期"
        )


def _reject_invalid_relative_quantity(raw: str) -> None:
    """拒绝数量本身非法的相对时间，别让后面的端点解析把它读成别的日期。

    「近-2日」「近1.5月」「过去一月半」以前都会滑到 `_DATE_TOKEN`：
    分别被读成当月 2 日、5 月、1 月——数字看着正常，日期完全不是用户说的。
    这里只拦**数量写法**，正数窗口（近7天、近2个月、过去30天）和「近半年」照常放行。
    """
    match = _RELATIVE_QUANTITY.match(raw)
    if not match:
        return
    quantity = match.group(2).replace(" ", "")
    # 负数/小数要认排版变体：Unicode 减号 `−`、全角连字符 `－`、全角加号 `＋`、
    # 全角小数点 `．`。只认 ASCII 的话「近−2日」「近＋2日」「近1．5月」「近.5月」
    # 会绕过这里，被日期端点读成当月 2 日 / 5 月——数字看着正常，时间完全不是用户说的。
    if quantity[0] in "-+−－–—＋" or "." in quantity or "．" in quantity:
        raise ValueError(
            f"时间「{raw}」的数量必须是正整数（不支持负数或小数）。"
            f"要往前看几天就写「近N天」，要整月窗口就写「近N个月」"
        )
    # 「过去1月半」「近1年半」：半单位没有定义，不能猜成 1 个月 / 1 年。
    if raw[match.end() :].lstrip().startswith("半"):
        raise ValueError(
            f"时间「{raw}」里的「半」没有定义。要半年写「近半年」，"
            f"要 N 个半月请拆成明确的天数或起止日期"
        )


#: 单日 / 单月 / 单年要当成一个**完整**的时间表达式来认：端点之外只允许空白、
#: 标点、明确的相对基准（去年 / 上个月…）、「前2月」的「前」、单位后缀
#: （`9月份`、`2026年度`）和「当天 / 当日」这类不改变日期的修饰。
#: 句子里还夹着没读懂的内容时（`大约9月25日`、`9月25日以后`），不能从里面挑一个
#: 日期就静默查一天——那可能正是用户没说完的另一端，起点或终点会被悄悄换掉。
_TIME_NOISE = re.compile(r"[\s，。,.；;、!?！？：:…⋯\"'“”‘’「」『』（）()的]")
_RELATIVE_BASE_WORDS = tuple(word for word, _, _ in _RELATIVE_BASES)


def _strip_time_noise(text: str) -> str:
    return _TIME_NOISE.sub("", text or "")


def _start_prefix_ok(
    before: str, token: re.Match[str], *, connectors: bool = False
) -> bool:
    """端点前只允许空白/标点、相对基准词或「前2月」的「前」。

    `connectors=True` 时还允许「从 / 自」——那是开口区间和双端区间起点的
    明确连接词（「自从」连着写也认）。
    """
    residual = _strip_time_noise(before)
    if connectors:
        # 「自从」也能用：两个连接词都是起点结构的一部分，连着写不算没读懂。
        while residual[:1] in {"从", "自"}:
            residual = residual[1:]
    if not residual or residual in _RELATIVE_BASE_WORDS:
        return True
    return residual == "前" and bool(token.group("cn_m"))


def _endpoint_tail_ok(after: str, token: re.Match[str]) -> bool:
    """端点后只允许空白/标点、单位后缀与不改变日期的「当天 / 当日」。

    单日、双端区间的终点和开口区间的起点共用这一份判据：
    `9月份`、`2026年度` 是单位后缀，可以；`下午`、`不含当天`、`左右`
    这些会改变或没法确定口径的内容必须留给澄清。
    """
    residual = _strip_time_noise(after)
    for word in ("当天", "当日"):
        residual = residual.replace(word, "")
    if token.group("cn_m") or token.group("cn_ym"):
        residual = residual.replace("份", "")
    if token.group("cn_y"):
        residual = residual.replace("度", "").replace("全年", "").replace("整年", "")
    return not residual


def _range_gap_ok(gap: str) -> bool:
    """双端区间两个端点之间：必须有连接词，至多一个相对基准词，其余只能是标点。"""
    residual = _strip_time_noise(gap)
    if not _RANGE_CONNECTIVE.search(residual):
        return False
    residual = _RANGE_CONNECTIVE.sub("", residual)
    # 只允许**一个**相对基准词（`到本月`、`到去年`）；「到去年今年」这种
    # 自相矛盾的基准组合不能替用户挑一个。
    for word in sorted(_RELATIVE_BASE_WORDS, key=len, reverse=True):
        if word in residual:
            residual = residual.replace(word, "", 1)
            break
    return not residual


def _check_brackets(
    expr: str,
    spans: list[re.Match[str]],
    masked: str,
    endpoints: list[tuple[date, date]],
    today: date,
) -> None:
    """括号内容只接受**无歧义的正向说明**，否则请用户改写。

    允许：
      - `（含）` / `（含当日）` / `（含当天）`：不指向具体日期，不改变口径；
      - `（含9月25日）` / `（含3月）`：完整复述**紧邻的上一个端点**，同语义。
    拒绝：
      - `不含 / 除外 / 扣除` 这类排除条件——查询是闭区间，忽略它会静默查错；
      - `含去年9月25日` 这类换了基准的日期——不能丢掉「去年」只认数字 token；
      - 其他任何没读懂的内容。
    写清楚实际要包含的起止日期，比替用户猜边界安全。
    """
    if not spans:
        return
    tokens = list(_DATE_TOKEN.finditer(masked))
    for span in spans:
        inner = span.group(0)[1:-1]
        content = _strip_time_noise(inner)
        if content in {"含", "含当日", "含当天"}:
            continue
        if any(word in content for word in ("不含", "不包含", "除外", "除了", "扣除", "剔除")):
            raise ValueError(
                f"时间「{expr}」的括号注记排除了某天，不能按原样执行；"
                f"请写出实际要包含的起止日期（如 2026-09-01 到 2026-09-25）"
            )
        # 「含」之后的部分**按原文**找日期 token：日期自身的 `.` / `-` / `/`
        # 是 token 的一部分，不能随通用标点一起剥掉——`（含2026.9.25）` 先剥点号
        # 会变成 7 位数字 `2026925`，把一条合法的同义复述误判成没读懂。
        # 只校验 token 两侧：空白 / 标点和注记自己的相对基准词，别处有字就拒绝。
        rest = inner[inner.index("含") + 1 :] if content.startswith("含") else ""
        matches = list(_DATE_TOKEN.finditer(rest))
        previous = [token for token in tokens if token.end() <= span.start()]
        adjacent = endpoints[len(previous) - 1] if previous else None
        # 注记里的日期前可以带**自己的相对基准词**（`含去年9月25日`），但除此之外
        # 不能再有别的内容；是否同语义由下面按基准解析后和相邻端点比对决定。
        base_text = _strip_time_noise(rest[: matches[0].start()]) if len(matches) == 1 else ""
        if (
            not rest
            or len(matches) != 1
            or (base_text and base_text not in _RELATIVE_BASE_WORDS)
            or _strip_time_noise(rest[matches[0].end() :])
            or adjacent is None
        ):
            raise ValueError(
                f"时间「{expr}」的括号内容没能确认为对端点的说明，不能按原样执行；"
                f"请写出实际要包含的起止日期（如 2026-09-01 到 2026-09-25）"
            )
        # **注记自己的相对词要生效**：`含去年9月25日` 的「去年」是基准信息，
        # 只扫数字 token 会把它当成今年的 09-25，和端点「对上」后照样静默执行。
        segment = _relative_base(rest, today)
        if segment is not None:
            parsed = _parse_token(matches[0], segment, prev=None)
        else:
            parsed = _parse_token(matches[0], today, prev=adjacent[0])
        if parsed != adjacent:
            raise ValueError(
                f"时间「{expr}」的括号注记与查询区间不一致，不能按原样执行；"
                f"请写出实际要包含的起止日期（如 2026-09-01 到 2026-09-25）"
            )


def resolve_time(expr: str, today: date | None = None, tz: str = "") -> TimeSlot:
    """把自然语言时间表达解析成具体日期。

    解析不了就抛错让上游反问用户——不猜时间，猜错的时间比缺时间更糟。

    tz 是这批数据所属数仓的时区，来自指标卡片的 partition.timezone。
    数仓里的表按哪个时区切分区是逐表定的，所以时区是卡片属性而不是全局配置。
    """
    today = today or today_in(tz)
    raw = _arabic_date_numbers((expr or "").strip())
    if not raw:
        # 没给时间：按数据产出的常识默认到昨天，并在输出里说明
        return TimeSlot(expr="（未指定，默认昨天）", resolved=_iso(today - timedelta(days=1)))

    # 句末标点不该改变时间语义：`过去2月。` 以前匹配不上 `_PATTERNS` 的相对词，
    # 滑到端点解析后被读成「2 月」整月（静默查错区间，还不会触发成本提醒）。
    # **相对词和端点必须在同一份去尾标点的表达式上匹配**，否则「相对词命中、
    # 端点仍带标点」两种口径会打架。`raw` 继续用于展示与错误消息里的原话。
    # 中文省略号 `……`、全角冒号 `：` 与半角冒号 `:` 也在里面：它们和句号一样
    # 常被随手打在句尾，漏掉任何一个，`过去7日：` 都会被读成「当月 7 号」一天。
    # **横线类不在此列**：`9月1日-` 的横线是残缺区间标志，去掉它就会静默查成单日。
    text = raw.rstrip(" \t\r\n，。,.；;、!?！？：:…⋯") or raw
    # 中英文括号的内容先整体隔离（等长空格遮掉），里面的日期一律不参与端点计数：
    # 以前只遮含「含」字的括号，「9月1日到9月25日（除外9月20日）」的 09-20 会被
    # 当成终点（查 09-01 ~ 09-20，既查了被排除的那天又漏了后半段），未闭合括号里
    # 的日期同样会冒充终点。遮掉不等于认可——内容能不能接受由 `_check_brackets`
    # 按端点语义判断，`含去年9月25日` 这类换了基准的注记必须拒绝。
    text, bracket_spans = _isolate_brackets(expr, text)

    _reject_split_relative_base(text)
    _reject_invalid_relative_quantity(text)

    # ---- 顺序：先「相对时间」词，再日期端点 ----
    # `_PATTERNS` 全是 `^...$` 全串锚定，永远不会和「区间」写法冲突（区间里要么有
    # "到/~/至"，要么就是两端日期，一条相对时间词都匹配不上），所以它放在前面是安全的。
    # **反过来放会静默错数**：`_PATTERNS` 里 `近N日` 的「7日」会被 `_DATE_TOKEN` 的
    # 裸 `cn_d` 抢走，把「近7日」读成"当月 7 号"**一天**——数字偏小 1/N，而扫描量
    # 同步偏小（成本门控抓不到），SQL 合法、分区存在、图照出，界面上毫无异常。
    # 钉住它的测试：`tests/test_partition.py::test_近N日不能退化成当月某一天`。
    relative = _match_relative(text, today)
    if relative is not None:
        return relative
    # 明确以相对数量窗口开头，却整句没被读懂（句尾还挂着没认出来的字符）：
    # 后面的端点解析会把「2月」「7日」当成日历日期，查成与用户所说无关的区间。
    # 宁可报错让用户换一种写法，也不静默落到另一个日期。
    if _RELATIVE_WINDOW_PREFIX.match(text):
        raise ValueError(
            f"时间「{expr}」像是一个相对时间窗口，但没能完整读懂；"
            f"请写成「近7天」「过去2个月」这样的完整表达，或写明起止日期"
        )

    # 再抓日期端点（**任意区间都从这儿来**）：
    #   两个以上端点 → 区间（第一个当起点、最后一个当终点），"到/至/~/-"甚至没分隔符都认
    #   一个端点 → 是完整一天就是单日；是月/年就是那个周期
    endpoints = parse_range_endpoints(text, today)
    # 「9月1日以来 / 起 / 开始 / 至今」：**只有一个端点但有开口后缀**，另一端是
    # 已产出的最后一天（T-1）。这不是缺一端，不能走下面那条拒绝，更不能当成单日。
    # 必须排在 `_RANGE_MARKERS` 之前：「至今」里就含「至」。
    # 遮掉注记后可能留下尾随空格，先去掉再判断后缀是否真的在句尾。
    opened = text.rstrip()
    open_suffix = _OPEN_SUFFIX.search(opened) if len(endpoints) == 1 else None
    if len(endpoints) == 1 and open_suffix:
        token = next(_DATE_TOKEN.finditer(text), None)
        # **开口后缀要检查整条尾巴**：起点结构、日期和开口词之间都只能有空白 /
        # 标点 / 单位后缀。`9月1日下午起` 的「下午」、`9月1日不含当天起` 的
        # 「不含当天」都在改变口径，不能丢掉它们按 09-01 直接查。
        if (
            token is None
            or not _start_prefix_ok(text[: token.start()], token, connectors=True)
            or not _endpoint_tail_ok(text[token.end() : open_suffix.start()], token)
        ):
            # 开口词在，但起点结构不完整：不能替用户把末端截到昨天，先请改写。
            raise ValueError(
                f"时间「{expr}」像是以某天为起点的开口区间，但没能完整读懂；"
                f"请写成「2026-09-01 以来」这样的完整表达，或写明起止日期"
            )
        _check_brackets(expr, bracket_spans, text, endpoints, today)
        start = endpoints[0][0]
        last = today - timedelta(days=1)
        if start > last:
            raise ValueError(
                f"时间「{expr}」的起点是 {_iso(start)}，而数仓到 {_iso(last)} 才有产出。"
                f"请把起点改到今天之前，或直接写明起止日期"
            )
        return TimeSlot(
            expr=raw,
            resolved=_iso(last),
            is_range=True,
            range_start=_iso(start),
            range_end=_iso(last),
        )
    if (
        len(endpoints) == 1
        and _OPEN_SUFFIX_ANY.search(opened)
        and not _OPEN_SUFFIX.search(opened)
    ):
        # 「9月1日以来【」：开口词在，但句尾还有没认出来的字符，整句没读懂。
        # 不能把「以来」丢掉、按 09-01 单日静默执行——用户明确要的是开口区间。
        raise ValueError(
            f"时间「{expr}」像是以某天为起点的开口区间，但没能完整读懂；"
            f"请写成「2026-09-01 以来」这样的完整表达，或写明起止日期"
        )
    if len(endpoints) == 1:
        token = next(_DATE_TOKEN.finditer(text), None)
        if token and (
            _UPPER_BOUND_PREFIX.search(text[: token.start()])
            or _UPPER_BOUND_SUFFIX.match(text[token.end() :])
        ):
            # 「截止9月25日」「9月25日前 / 之前」：只有上界，没有起点。
            # 以前会当成 09-25 单日静默执行——用户以为在查「到某天为止」的累计，
            # 实际只拿到那一天。起点不能猜，直接请用户补。
            raise ValueError(
                f"时间「{expr}」只识别到一个端点（只有结束日、缺少起点）；"
                f"请写明起始日期，或改用完整区间（如 2026-09-01 到 2026-09-25）"
            )
    if len(endpoints) == 1 and (
        _RANGE_MARKERS.search(opened)
        # 最后一个端点之后还留着横线/连接词，说明区间被没认出来的字符截断了
        # （`9月1日-【`）。只认「末尾横线」会漏掉这一种，静默缩成单日。
        or _RANGE_MARKER_TAIL.search(_tail_after_last_endpoint(opened))
    ):
        # 「从3月到」「3月1日到昨天」「截至3月」都只有一个可识别的数字端点。
        # 以前会把它当成单个月份/单日静默查下去，用户以为查的是区间——
        # 区间缺一端就**不能猜**，把看到的和缺的都**说出来**。
        # **用去尾标点后的 `opened` 判断**：`9月1日-。` 的 ASCII 横线在句号前，
        # 按 `raw` 判会漏掉它，残缺区间就被当成 09-01 单日静默执行。
        raise ValueError(
            f"时间「{expr}」像一段区间，但只识别到一个端点；请写明起止日期"
            f"（如 2026-03-01 到 2026-03-15），或只写单个日期/月份"
        )
    if len(endpoints) == 1:
        _check_brackets(expr, bracket_spans, text, endpoints, today)
    if len(endpoints) == 1:
        token = next(_DATE_TOKEN.finditer(text), None)
        if token and not (
            _start_prefix_ok(text[: token.start()], token)
            and _endpoint_tail_ok(text[token.end() :], token)
        ):
            # 只认出一个日期，但句子里还有没读懂的内容（`大约9月25日`、
            # `9月25日以后`）。不能从这个日期直接当成单日静默执行：
            # 用户可能少写了另一端，猜出来的起点/终点会静默换掉口径。
            raise ValueError(
                f"时间「{expr}」只识别到一个日期，但没能完整读懂其余内容；"
                f"请补全时间口径（如 2026-09-01 到 2026-09-25），"
                f"或只写一个明确的日期 / 月份（如 2026-09-25、9月）"
            )
    if len(endpoints) > 2:
        # 多出来的日期没法确定是起点、终点还是第三个条件（`9月1日到9月10日到9月25日`），
        # 只取首尾会静默丢掉中间那段口径。宁可请用户写清楚。
        raise ValueError(
            f"时间「{expr}」识别到 {len(endpoints)} 个日期端点，多出来的日期没法确定口径；"
            f"请写明起止日期（如 2026-09-01 到 2026-09-25）"
        )
    if len(endpoints) == 2:
        tokens = list(_DATE_TOKEN.finditer(text))
        start, end = endpoints[0][0], endpoints[-1][1]
        # **跨年**：末段没写年、而且它的月份**早于**起点月份时，按"跨到次年"读
        # （「2025年12月到2月」= 2025-12 ~ 2026-02；「12月到2月」同理）。
        # 不加这一步的话，这两种**正常写法**会被判成"起点晚于终点"，报错还让人
        # "把顺序调一下"——而调顺序根本表达不出原意。
        #
        # 两道条件都刻意收窄：① 末段的年份必须是**继承**来的（自己写了年、或那一段
        # 带了「上月 / 去年」这种相对词的，都不许改）；② 月份要比起点小。
        # 不是"end < start 就 +1 年"：
        # 「9月15日到9月1日」那种**真写反**的区间（同月、日反了）在上一版会被
        # 悄悄读成跨年的一年区间——区间写宽是这个项目明确列为成本事故的形态
        # （数字错 + 扫描量按区间线性放大），宁可让用户重说一次。
        note = ""
        if end < start and _endpoint_year_is_inherited(text, today) and endpoints[-1][0].month < start.month:
            rolled = _plus_one_year(end)
            # 跨了几个月：`13 - 起点月 + 终点月`（12→2 与 11→1 都算 3 个月，12→11 算 12 个月）。
            # **不用天数**：按天数卡会让同为"三个月跨年窗口"的 11→1（91 天）被拒而
            # 12→2（89 天）放行——一个用户看不见、也解释不清的悬崖。
            months = 13 - start.month + endpoints[-1][0].month
            if months > _MAX_INFERRED_MONTHS:
                # 推断出来是个大区间（近一年）：多半是"少写一年"的笔误，也可能是真跨年。
                # 判据分不开，而猜错的代价是一年的扫描量——那就**别猜**，把两种读法都摆出来。
                raise ValueError(
                    f"时间区间「{raw}」的末段没写年份，按跨年读会是 "
                    f"{_iso(start)} ~ {_iso(rolled)}（跨 {months} 个月，超过 "
                    f"{_MAX_INFERRED_MONTHS} 个月就不自动推断了）。请把年份写全"
                    f"（比如 {_iso(start)} 到 {_iso(rolled)}），或者确认是不是把起止写反了"
                )
            end = rolled
            # **注记按跨年后的最终端点比对**：`去年12月1日到2月25日（含去年2月25日）`
            # 的末段会被滚到次年，注记若还拿调整前的 2025-02-25 比对，就会把一条
            # 指向区间外的注记当作一致而静默执行（实际 SQL 不含该日）；反过来
            # `（含今年2月25日）` 又会被误拒。这里同步更新端点，让下面 `_check_brackets`
            # 和最终查询窗口看到同一份日期。
            #
            # **用目标年份重新解析 token，不能只把结束日 +1 年**：`2023年12月到2月`
            # 的末段是「2月」这个整月，2023-02-28 加一年仍是 2024-02-28，而 2024 是
            # 闰年——`（含2月）` 会拿 02-28 去比对 2024-02-01 ~ 02-28，把一条正确注记
            # 误判成冲突；最终查询区间也少了闰日 02-29。重解析按目标年重算整月边界。
            reparsed = _parse_token(tokens[-1], rolled, prev=None)
            if reparsed is not None:
                endpoints[-1] = reparsed
                end = reparsed[1]
            else:
                endpoints[-1] = (_plus_one_year(endpoints[-1][0]), end)
            # **推断就要说出来**（同 `_period_slot` 的约定）：末段没写年，是我们替它
            # 选了"次年"。不说的话，用户在正文里只能看到一串分区字面量，得自己比对
            # 日期才知道系统按什么读的——而"12月到11月"这种**起点月恰好比终点月大 1**
            # 的写法，我们读成 12 个月，和"真写反"长得一模一样，判据分不开。
            # 这句话会串进 SQL 生成的 prompt、回答正文和 `partition_note`（图表页也会渲染）。
            note = (
                f"「{raw}」的末段没写年份，按**跨到次年**读作 "
                f"{_iso(start)} ~ {_iso(end)}"
            )
        # 括号注记在跨年回卷**之后**校验：比较对象必须是最终执行窗口的端点，
        # 不能是调整前的结束日（见上面 `endpoints[-1]` 的说明）。
        # 校验顺序沿用第 9 轮：注记问题优先于两侧语法报错（自然语言句尾还会带
        # 指标词，不能让「支付金额」的尾巴把真正的注记冲突盖成语法错误）。
        _check_brackets(expr, bracket_spans, text, endpoints, today)
        if (
            not _start_prefix_ok(text[: tokens[0].start()], tokens[0], connectors=True)
            # 两个端点之间必须有明确的连接词，「9月1日 9月25日」这种只是并排
            # 两个日期，不能替用户猜成区间；中间除连接词外只允许相对基准词。
            or not _range_gap_ok(text[tokens[0].end() : tokens[1].start()])
            or not _endpoint_tail_ok(text[tokens[1].end() :], tokens[1])
        ):
            raise ValueError(
                f"时间「{expr}」像一段区间，但没能完整读懂其余内容；"
                f"请写明起止日期（如 2026-03-01 到 2026-03-15），或只写单个日期/月份"
            )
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
            note=note,
        )
    if len(endpoints) == 1:
        start, end = endpoints[0]
        if start == end:
            return TimeSlot(expr=raw, resolved=_iso(start))
        # 月 / 年这类"未结束的周期"末端取昨天，见 _period_slot
        return _period_slot(raw, start, end, today)

    # 相对时间词已经在函数开头试过了（`_match_relative`）——这里再没有别的可试，
    # 只能如实说"没看懂"，绝不猜时间。
    raise ValueError(
        f"没看懂时间「{expr}」。可以说：昨天、近 7 天、近 3 个月、近半年、上周、上月，"
        f"或具体日期 2026-09-23"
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


#: 扫多少个分区就该提醒一句（事前成本预估）。日分区表上 90 天 = 一个季度。
#: `QIULIWA_ODPS_MAX_SCAN_BYTES`（默认 50GB）是**事后**的硬门控（MC 拒掉、不计费），
#: 这条是**事前**的提醒——用户看到"要扫 180 个分区"还有机会把问题问窄一点。
_COST_WARN_PARTITIONS = 90


def _cost_hint(start: str, end: str, partitions_per_day: int = 1) -> str:
    """要扫的分区多到值得提醒时给一句，否则空串。

    区间两端都是**代码算出来**的（`resolve_time` → `to_partition_literals`），所以
    "要扫几个分区"是确定性可算的——不必等接了 MC 的成本接口才知道。一条日分区表上的
    大区间，扫描量是按区间线性放大的。
    """
    try:
        days = (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days + 1
    except ValueError:  # 非 yyyyMMdd 的分区格式（少数表按月）——算不出来就别说
        return ""
    partitions = days * max(1, partitions_per_day)
    if partitions <= _COST_WARN_PARTITIONS:
        return ""
    scope = (
        f"{partitions} 个分区（{days} 天 × {partitions_per_day} 个小时分区）"
        if partitions_per_day > 1
        else f"{partitions} 个分区（{start} ~ {end}）"
    )
    return (
        f"这一问要扫 {scope}，扫描量按区间线性放大——"
        f"能把时间问窄一点就问窄一点"
    )


def _metadata_partitions(
    checker: PartitionChecker,
    table: str,
    partition_key: str,
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
) -> list[str] | None:
    """一次性拿到表的分区值；数据源不支持（或 fixture 没声明）时返回 None。

    `None` 和 `[]` 必须分开：前者是「没有元数据，核不了覆盖」，后者是
    「表一个分区都没有」。混成一种的话，未声明的 fixture 表会被误判成空表。
    """
    method = getattr(checker, "list_partitions", None)
    if method is None:
        return None
    try:
        values = method(
            table, partition_key, is_cancelled=is_cancelled, deadline=deadline
        )
    except NotImplementedError:
        return None
    if values is None:
        return None
    return sorted({str(value) for value in values})


def _partition_day(value: str) -> date:
    return date(int(value[:4]), int(value[4:6]), int(value[6:8]))


def _daily_partitions(values: list[str]) -> list[str]:
    """只保留**真实日历日期**的 8 位分区。

    `00000000` 这类占位分区和 `20260230` 这类不存在的日期都不是可用的一天；
    混进 `min()` 会在 `date(0, 0, 0)` 上抛 `year 0 is out of range`，让正常区间
    查询整个失败。元数据里只有这类值时由调用方给既有的「不是 yyyymmdd」提示。
    """
    days: list[str] = []
    for value in values:
        if len(value) != 8 or not value.isdigit():
            continue
        try:
            _partition_day(value)
        except ValueError:
            continue
        days.append(value)
    return days


def _table_key(table: str) -> str:
    """表名的比较键：去反引号、去空白、忽略大小写。"""
    return table.replace("`", "").strip().lower()


def _missing_days(known: set[str], start: date, end: date) -> list[str]:
    missing: list[str] = []
    cursor = start
    while cursor <= end:
        value = format_partition(cursor)
        if value not in known:
            missing.append(value)
        cursor += timedelta(days=1)
    return missing


def _slot_bounds(slot: TimeSlot) -> tuple[date, date]:
    """时间槽的起止日。单日槽的 `range_start` 是空的，取 `resolved`。"""
    if slot.is_range and slot.range_start and slot.range_end:
        return date.fromisoformat(slot.range_start), date.fromisoformat(slot.range_end)
    day = date.fromisoformat(slot.resolved)
    return day, day


def _covered_range(
    slot: TimeSlot,
    table: str,
    values: list[str],
    fallback_days: int,
    zero_when_missing: bool = False,
) -> tuple[str, str, str]:
    """把「请求区间」和「表里真实存在的分区」对齐，返回实际可查的 (起, 止, 说明)。

    与旧逻辑的区别：区间中间缺一天也会失败，而不是只探末端。三种情况分开处理：

    - 请求起点早于表的历史起点：**裁到有效起点**（那些天表本来就没有），并说明；
      只有整段都早于历史时才报错。
    - 末端没产出：在 `fallback_days` 天内往回找；找不到可用末端就如实失败。
    - 有效区间内部缺天：明确失败，绝不拿「末端有数」当整段完整。

    `zero_when_missing=True` 用于卡片明确声明「缺分区按 0 计」的单表指标：
    不缩区间、不回退到前一天，保留请求区间并列出缺的日期；SQL 查不到行的
    日期由调用方补 0。历史起点之前的日期仍然裁掉，不和「当天是 0」混在一起。

    这里查的是**元数据**（分区清单），不扫事实表；单日路径仍走低成本的
    `partition_exists` 探测。
    """
    requested_start, requested_end = _slot_bounds(slot)
    if not values:
        if zero_when_missing:
            return (
                format_partition(requested_start),
                format_partition(requested_end),
                f"{table} 没有任何分区，整段按 0 计",
            )
        # **空表和"没有元数据"要分开**：`None` 走旧探测，`[]` 是这张表一个分区
        # 都没有——无论回退几天都不可能有数，直接如实失败。
        raise PartitionNotReady(
            f"{table} 还没有任何分区（{requested_start.isoformat()} ~ "
            f"{requested_end.isoformat()}）。"
            f"通常是这张表还没上线或首次产出未跑完——请确认表名，或稍后再试"
        )
    known_values = _daily_partitions(values)
    if not known_values:
        raise PartitionNotReady(
            f"{table} 的分区值不是 yyyymmdd，没法核对 {requested_start.isoformat()} ~ "
            f"{requested_end.isoformat()} 的覆盖情况。请确认卡片的分区键与格式声明"
        )
    known = set(known_values)
    known_start = _partition_day(min(known_values))
    effective_start = max(requested_start, known_start)
    notes: list[str] = []
    if effective_start > requested_start:
        notes.append(
            f"请求的起点 {requested_start.isoformat()} 早于 {table} 的历史起点 "
            f"{known_start.isoformat()}，实际从 {effective_start.isoformat()} 起算"
        )
    if effective_start > requested_end:
        if zero_when_missing:
            return (
                format_partition(requested_start),
                format_partition(requested_end),
                f"{table} 在 {requested_start.isoformat()} ~ {requested_end.isoformat()} "
                f"没有分区，整段按 0 计",
            )
        raise PartitionNotReady(
            f"{table} 在 {requested_start.isoformat()} ~ {requested_end.isoformat()} "
            f"之间没有可用分区（表的历史从 {known_start.isoformat()} 开始）。"
            f"请换一个区间，或确认这张表是不是还没上线"
        )

    if zero_when_missing:
        missing = _missing_days(known, effective_start, requested_end)
        if missing:
            shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            notes.append(f"{table} 缺 {shown}（共 {len(missing)} 天）分区，按 0 计")
        return (
            format_partition(effective_start),
            format_partition(requested_end),
            "；".join(notes),
        )

    candidate = requested_end
    offset = 0
    while format_partition(candidate) not in known:
        if candidate <= effective_start or offset >= max(0, fallback_days):
            break
        candidate -= timedelta(days=1)
        offset += 1
    if candidate < effective_start or format_partition(candidate) not in known:
        raise PartitionNotReady(
            f"{table} 的 {format_partition(requested_end)} 分区还没有数据，"
            f"往前回退 {fallback_days} 天也没有。请稍后再试，或指定更早的日期。"
            f"注意：这不是 0，是查不到"
        )

    missing = _missing_days(known, effective_start, candidate)
    if missing:
        shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
        raise PartitionNotReady(
            f"{table} 在 {effective_start.isoformat()} ~ {candidate.isoformat()} "
            f"的有效区间内缺少分区 {shown}（共 {len(missing)} 天）。"
            f"中间缺天时整段合计会偏小，不能当成完整区间汇报——"
            f"请补数后再查，或把区间改到已完整产出的那一段"
        )
    if candidate != requested_end:
        notes.append(
            f"{format_partition(requested_end)} 分区尚未产出，统计区间已缩到 "
            f"{format_partition(effective_start)} ~ {format_partition(candidate)}"
        )
    return format_partition(effective_start), format_partition(candidate), "；".join(notes)


def _covered_range_multi(
    slot: TimeSlot,
    tables: list[str],
    lists: dict[str, list[str]],
    fallback_days: int,
    optional: set[str] | None = None,
) -> tuple[str, str, str]:
    """多表共用同一个区间：起点取**必需**分量表有效起点的最大值，末端要找
    **必需**分量表共同的末端。

    声明了 `missing: zero` 的分量表不参与区间锚定：它缺的那几天由
    compute.expression 的 coalesce(·, 0) 兜底，回答里会注明按 0 计。
    其余分量表仍按原规则要求整段完整——一边有数、一边没数又没声明兜底时，
    算出来的比率看着像个正常数字，正是这套系统最危险的失败形态。
    """
    optional = optional or set()
    required = [table for table in tables if _table_key(table) not in optional]
    if not required:
        raise PartitionNotReady(
            "这张多表指标的所有分量表都声明了 missing: zero——"
            "至少要有一张表负责判断数据是否已产出，否则整段没有产出也会被当成 0"
        )

    known_by_table: dict[str, set[str]] = {}
    known_starts: dict[str, date] = {}
    requested_start, requested_end = _slot_bounds(slot)
    for table in tables:
        daily = _daily_partitions(lists[table])
        if not lists[table]:
            # **空表和"没有元数据"要分开**：`None` 走旧探测，`[]` 是这张表一个分区
            # 都没有。`missing: zero` 的分量表可以按 0 计（退款这种「某天确实可能
            # 没有发生」的口径）；其余表无论回退几天都不可能有数，直接如实失败。
            if _table_key(table) in optional:
                known_by_table[table] = set()
                continue
            raise PartitionNotReady(
                f"{table} 还没有任何分区（{requested_start.isoformat()} ~ "
                f"{requested_end.isoformat()}）。"
                f"通常是这张表还没上线或首次产出未跑完——请确认表名，或稍后再试"
            )
        if not daily:
            raise PartitionNotReady(
                f"{table} 的分区值不是 yyyymmdd，没法核对 {requested_start.isoformat()} ~ "
                f"{requested_end.isoformat()} 的覆盖情况。请确认卡片的分区键与格式声明"
            )
        known_by_table[table] = set(daily)
        known_starts[table] = _partition_day(min(daily))

    effective_start = max(requested_start, *(known_starts[table] for table in required))
    notes: list[str] = []
    if effective_start > requested_start:
        late = [
            f"{table}（{known_starts[table].isoformat()} 起）"
            for table in required
            if known_starts[table] > requested_start
        ]
        notes.append(
            f"请求的起点 {requested_start.isoformat()} 早于部分表的历史起点"
            f"（{'、'.join(late)}），实际从 {effective_start.isoformat()} 起算"
        )
    if effective_start > requested_end:
        raise PartitionNotReady(
            f"这几张表在 {requested_start.isoformat()} ~ {requested_end.isoformat()} "
            f"之间没有共同可用的分区（各表历史起点："
            f"{'、'.join(f'{table} {known_starts[table].isoformat()}' for table in required)}）。"
            f"请换一个区间，或确认这些表是不是还没上线"
        )

    def all_have(day: date) -> bool:
        value = format_partition(day)
        return all(value in known_by_table[table] for table in required)

    candidate = requested_end
    offset = 0
    while not all_have(candidate):
        if candidate <= effective_start or offset >= max(0, fallback_days):
            break
        candidate -= timedelta(days=1)
        offset += 1
    if candidate < effective_start or not all_have(candidate):
        missing = "、".join(
            f"{table} 缺 {format_partition(requested_end)}"
            for table in required
            if format_partition(requested_end) not in known_by_table[table]
        )
        raise PartitionNotReady(
            f"这几张表在 {format_partition(requested_end)} 没有共同可用的分区"
            f"（{missing}；往前回退 {fallback_days} 天也没有）。"
            f"两边分区对不齐时算出来的是「一边有数、一边没数」的比率，"
            f"看着像个正常数字，实际没有意义。请稍后再试，或指定更早的区间"
        )

    for table in required:
        missing = _missing_days(known_by_table[table], effective_start, candidate)
        if missing:
            shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            raise PartitionNotReady(
                f"{table} 在 {effective_start.isoformat()} ~ {candidate.isoformat()} "
                f"的有效区间内缺少分区 {shown}（共 {len(missing)} 天）。"
                f"多表指标要求每张必需分量表在整段上都有数据——中间缺天时比率会失真，"
                f"请补数后再查，或把区间改到完整产出的那一段"
            )
    if candidate != requested_end:
        notes.append(
            f"{format_partition(requested_end)} 分区尚未产出，统计区间已缩到 "
            f"{format_partition(effective_start)} ~ {format_partition(candidate)}"
        )

    # 可缺分量：它缺的每一天，SQL 都会用 coalesce(·, 0) 兜底，所以注记也要
    # 逐日说清楚（包括表的历史起点之前的天——那些天同样按 0 计）。
    for table in tables:
        if _table_key(table) not in optional:
            continue
        known = known_by_table[table]
        if not known:
            notes.append(f"{table} 在统计区间内没有分区，按 0 计")
            continue
        missing = _missing_days(known, effective_start, candidate)
        if missing:
            shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            notes.append(f"{table} 在 {shown} 缺少分区（共 {len(missing)} 天），按 0 计")
    return format_partition(effective_start), format_partition(candidate), "；".join(notes)


def _expected_hourly_count(day: str, tz_name: str) -> int:
    """一个自然日应有多少个小时分区。

    春令时切换日只有 23 个墙钟小时；秋令时 25 小时但表的 pt 标签通常仍是
    00~23（重复的 01 时合并），按 24 计。时区信息缺失时退回 24。
    """
    if not tz_name:
        return 24
    try:
        zone = ZoneInfo(tz_name)
        current = date(int(day[:4]), int(day[4:6]), int(day[6:8]))
        start = datetime.combine(current, datetime.min.time(), tzinfo=zone)
        end = datetime.combine(current + timedelta(days=1), datetime.min.time(), tzinfo=zone)
        # 同一 tzinfo 的 aware datetime 相减按墙钟算，得到恒 24；必须换成 UTC 再减。
        hours = int(
            (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds()
            // 3600
        )
    except Exception:  # noqa: BLE001 — 时区数据缺失/日期非法时按常规日
        return 24
    return 23 if hours == 23 else 24


def resolve_partition_or_raise(
    slot: TimeSlot,
    table: str,
    checker: PartitionChecker,
    partition_key: str = "pt",
    fallback_days: int = 1,
    *,
    # 卡片声明「缺分区按 0 计」时：单日不回退到前一天，区间不缩末端，
    # 缺的日期保留在统计范围里，由调用方补 0 并注明。
    zero_when_missing: bool = False,
    # 埋点小时表：pt=yyyyMMddHH。返回给调用方的是 **8 位日边界**，SQL 渲染时
    # 再扩成当天 00~23 时；这样消息、成本提示和日粒度分组都仍按天走。
    hourly: bool = False,
    # 小时表所在时区：用于判断夏令时切换日（春令时 23 小时）需要多少个分区。
    timezone_name: str = "",
    # `is_cancelled` **不留默认值**：留了之后"忘了传"是静默的——调用方以为
    # 取消了会停，实际那一串网络往返照跑（用户关掉页面还在花钱）。
    # 必填之后忘传就是 TypeError，任何走到这条路径的测试都会立刻发现。
    # 确实没有取消通道的地方（脚本、一次性工具）显式传 None。
    is_cancelled: Callable[[], bool] | None,
    deadline: float = 0.0,
) -> tuple[str, str, str]:
    """解析分区并检查是否已产出。返回 (起始, 结束, 给用户看的说明)。

    分区未产出时的处置顺序：
      1. 回退到更早的分区（默认回退 1 天 = T-2），并明确告知用户
      2. 回退也没数据 → 抛 PartitionNotReady，让上层如实说"数据未产出"

    **绝不返回空结果当 0**：用户看到"昨天 DAU 为 0"会以为业务出了问题，
    而实际只是分区没跑。宁可说"我查不到"。

    `zero_when_missing=True` 的卡片（如退款金额/笔数）例外：分区缺失时
    不把它当成「数据未产出」，保留请求日期/区间并注明按 0 计，由调用方补 0。
    """
    start, end = to_partition_literals(slot, DEFAULT_PARTITION_FORMAT)

    # 时间被代码**替换**过时（问「今年」、而今年还没有已产出的分区 → 退到上一个
    # 完整周期），那句话要跟着数走：它串进 `partition_note`，而后者进回答正文和
    # 图表页的元信息。不串的话，图表标题会写"今年"而数据是去年。
    _sub = slot.note

    def _say(text: str, actual_start: str | None = None, actual_end: str | None = None) -> str:
        # 事前成本预估按**实际要扫的区间**算：区间被裁到历史起点或末端回退之后，
        # 拿请求区间去提醒会多报（甚至把一次几天的查询说成要扫几百天）。
        cost = _cost_hint(
            actual_start or start,
            actual_end or end,
            partitions_per_day=24 if hourly else 1,
        )
        parts = [part for part in (_sub, cost, text) if part]
        return "；".join(parts)

    def _single(value: str, note: str) -> tuple[str, str, str]:
        return value, value, _say(note, value, value)

    if hourly:
        values = _metadata_partitions(checker, table, partition_key, is_cancelled, deadline)
        if values is None:
            # 没有元数据（fixture / 旧桩）：探几个代表小时，全部存在才算一天完整。
            requested_start, requested_end = _slot_bounds(slot)
            complete_days: list[str] = []
            cursor = requested_start
            while cursor <= requested_end:
                day = format_partition(cursor)
                probes = ("00", "06", "12", "18", "23")
                if all(
                    checker.partition_exists(
                        table, partition_key, day + hour, is_cancelled=is_cancelled
                    )
                    for hour in probes
                ):
                    complete_days.append(day)
                cursor += timedelta(days=1)
            day_values = complete_days
        else:
            # 一天完整 = 24 个小时分区都在；末端未跑完的日子不能被当成整天，
            # 否则 DAU 会被静默低估。
            counts: dict[str, int] = {}
            for value in values:
                text = str(value)
                if len(text) >= 10 and text[:8].isdigit():
                    counts[text[:8]] = counts.get(text[:8], 0) + 1
            day_values = sorted(
                day for day, count in counts.items()
                if count >= _expected_hourly_count(day, timezone_name)
            )
        try:
            actual_start, actual_end, coverage_note = _covered_range(
                slot, table, day_values, fallback_days, zero_when_missing=zero_when_missing
            )
        except PartitionNotReady as error:
            raise PartitionNotReady(_say(str(error))) from None
        return actual_start, actual_end, _say(coverage_note, actual_start, actual_end)

    # `and not slot.is_range`：区间问法会**塌成一天**——"本周""本月"在周一/月初
    # 的 range_start 就等于 range_end。那种情况下回退到前一天，就是拿上周日/上月末
    # 的数回答"本周/本月"，而且提示里只说"回退了一天"，用户看不出跨了区间。
    # 区间问法一律走下面那条"只从末端往回缩、不越出起点"的路。
    if start == end and not slot.is_range:
        # 单日：向后找最近一个已产出的分区
        if checker.partition_exists(table, partition_key, end, is_cancelled=is_cancelled):
            return _single(end, "")
        if zero_when_missing:
            # 退款这种「某天没有发生」的口径：不能回退到前一天，
            # 否则会把前一天的退款额当成昨天的。
            return _single(
                end, f"{table} 的 {partition_key}={end} 分区不存在，按 0 计"
            )
        for offset in range(1, max(0, fallback_days) + 1):
            candidate = format_partition(date.fromisoformat(slot.resolved) - timedelta(days=offset))
            if checker.partition_exists(table, partition_key, candidate, is_cancelled=is_cancelled):
                return _single(candidate, f"{end} 分区尚未产出，已回退到 {candidate}")
        raise PartitionNotReady(
            _say(
                f"{table} 的 {partition_key}={end} 分区还没有数据，"
                f"通常是当天任务未跑完（{end} 的数据可能还没产出）。"
                f"请稍后再试，或指定更早的日期。注意：这不是 0，是查不到。"
            )
        )

    # 区间：有分区清单时，**逐日核对整段覆盖**。
    # 只探末端会漏掉中间缺天——未解析的缺口让合计静默偏小，而 SQL、图表、
    # 分区字面量看起来全都正常。这是本项目定义的头号失败形态。
    values = _metadata_partitions(checker, table, partition_key, is_cancelled, deadline)
    if values is not None:
        try:
            actual_start, actual_end, coverage_note = _covered_range(
                slot, table, values, fallback_days, zero_when_missing=zero_when_missing
            )
        except PartitionNotReady as error:
            raise PartitionNotReady(_say(str(error))) from None
        return actual_start, actual_end, _say(coverage_note, actual_start, actual_end)

    # 没有元数据又声明了按 0 计：不缩末端、不回退；SQL 查不到的日期由调用方补 0。
    if zero_when_missing:
        return start, end, _say(
            "没有分区元数据，按请求区间查询；缺的日期按 0 计", start, end
        )

    # 区间：数据源没有元数据能力时退回旧的末端探测。
    # 只从**末端**往回缩，起点保持不变；不能整体塌成一天——「本月」的末端必然是
    # 今天（永远未产出），塌缩会把 25 天的统计静默变成 1 天。
    if checker.partition_exists(table, partition_key, end, is_cancelled=is_cancelled):
        return start, end, _say("")

    end_day = date.fromisoformat(slot.range_end)
    for offset in range(1, max(0, fallback_days) + 1):
        candidate = format_partition(end_day - timedelta(days=offset))
        if candidate < start:
            break
        if checker.partition_exists(table, partition_key, candidate, is_cancelled=is_cancelled):
            return (
                start,
                candidate,
                _say(f"{end} 分区尚未产出，统计区间已缩到 {start} ~ {candidate}"),
            )

    # 文案要**对上事实**：显式区间拿不到"上一个周期"的定义时会塌成单日
    # （`_period_slot` 的 `previous is None` 分支），那时说"这个区间里没有"
    # 会让用户去怀疑区间，而实际是**那一天**没产出。
    if start == end:
        raise PartitionNotReady(
            _say(
                f"{table} 的 {partition_key}={start} 分区还没有数据，"
                f"往前回退 {fallback_days} 天也没有。请稍后再试，或指定更早的日期。"
                f"注意：这不是 0，是查不到。"
            )
        )
    raise PartitionNotReady(
        _say(
            f"{table} 在 {start} ~ {end} 这个区间里没有可用分区（末端 {end} 尚未产出，"
            f"往前回退 {fallback_days} 天也没有）。请稍后再试，或指定更早的区间。"
            f"注意：这不是 0，是查不到。"
        )
    )


def resolve_partition_multi(
    slot: TimeSlot,
    tables: list[str],
    checker: PartitionChecker,
    partition_key: str = "pt",
    fallback_days: int = 1,
    *,
    # 声明了 `missing: zero` 的分量表：缺分区时按 0 计，不参与区间锚定。
    # 必须由卡片显式声明——缺分区既可能是真的 0，也可能是 ETL 没跑完，
    # 只有口径能判断，不能由执行层猜。
    optional_tables: Iterable[str] = (),
    # `is_cancelled` **不留默认值**：留了之后"忘了传"是静默的——调用方以为
    # 取消了会停，实际那一串网络往返照跑（用户关掉页面还在花钱）。
    # 必填之后忘传就是 TypeError，任何走到这条路径的测试都会立刻发现。
    # 确实没有取消通道的地方（脚本、一次性工具）显式传 None。
    is_cancelled: Callable[[], bool] | None,
    deadline: float = 0.0,
) -> tuple[str, str, str]:
    """多表指标的分区解析：所有**必需**分量表必须落在同一个完整区间上。

    为什么要逐张确认：关联的两边分区不同步时，算出来的是「今天有数的分子
    比还没产出的分母」——结果是 null 或者一个被放大的比率，看着像个正常数字。
    求和类尤其危险：一边是 0，退款率直接变成 0%，而 0% 是个看起来完全合理的值。

    `optional_tables` 里的分量表是例外：卡片明确声明了缺分区按 0 计（例如
    某天没有退款），它们缺的那些天由 compute.expression 的 coalesce 兜底，
    回答里会注明按 0 计；但至少要有一张必需表负责判断数据是否已产出。
    """
    if not tables:
        # 卡片没写分量表时，以前是 IndexError 直接穿透到最外层（用户看到"取数过程中出错"）。
        # 这是卡片配置问题，给一句能照着改的
        raise PartitionNotReady("这张多表指标卡片没写分量表（components[].table），先补卡片")

    optional_keys = {_table_key(table) for table in optional_tables}

    # 按**物理表**去重：同一张表出两个分量（角色CTR 就是）时只取一次元数据。
    # 键统一成去反引号的小写形式，`sitindw.dwd_x` 与 `` `sitindw`.`dwd_x` `` 算同一张。
    unique: dict[str, str] = {}
    for table in tables:
        key = _table_key(table)
        unique.setdefault(key, table)

    # **真单日**：按天点查共同分区，成本是「表数 × 回退天数」次点查，也就是
    # `partition_exists`；不能为了回退去翻全量分区清单。显式区间塌成一天
    # （本周末 / 本月首日）不算真单日——那种情况回退会跨出起点，
    # 返回答非所问，保持原来的起点边界。
    start, end = to_partition_literals(slot, DEFAULT_PARTITION_FORMAT)
    if start == end and not slot.is_range:
        requested = date.fromisoformat(slot.resolved)
        display = list(unique.values())
        required = [table for table in display if _table_key(table) not in optional_keys]
        optional_display = [table for table in display if _table_key(table) in optional_keys]
        if not required:
            raise PartitionNotReady(
                "这张多表指标的所有分量表都声明了 missing: zero——"
                "至少要有一张表负责判断数据是否已产出，否则整段没有产出也会被当成 0"
            )
        missing_at_request: list[str] = []
        for offset in range(0, max(0, fallback_days) + 1):
            candidate = format_partition(requested - timedelta(days=offset))
            missing = [
                table
                for table in required
                if not checker.partition_exists(
                    table, partition_key, candidate, is_cancelled=is_cancelled
                )
            ]
            if offset == 0:
                missing_at_request = missing
            if not missing:
                note = (
                    ""
                    if offset == 0
                    else f"{start} 分区尚未产出，已回退到 {candidate}"
                )
                optional_missing = [
                    table
                    for table in optional_display
                    if not checker.partition_exists(
                        table, partition_key, candidate, is_cancelled=is_cancelled
                    )
                ]
                if optional_missing:
                    optional_note = "、".join(
                        f"{table} 在 {candidate} 无分区，按 0 计"
                        for table in optional_missing
                    )
                    note = "；".join(part for part in (note, optional_note) if part)
                pieces = [slot.note, _cost_hint(candidate, candidate), note]
                return candidate, candidate, "；".join(p for p in pieces if p)
        raise PartitionNotReady(
            f"{'、'.join(f'{table} 缺 {start}' for table in missing_at_request)}，"
            f"往前回退 {fallback_days} 天也没有所有分量表都齐的分区。"
            f"多表指标要求每张必需分量表在同一天都有数据——两边分区对不齐时算出来的比率"
            f"看着像个正常数字，实际没有意义。请稍后再试，或指定更早的日期。"
        )

    lists: dict[str, list[str]] = {}
    metadata_available = True
    for table in unique.values():
        values = _metadata_partitions(checker, table, partition_key, is_cancelled, deadline)
        if values is None:
            metadata_available = False
            break
        lists[table] = values

    if metadata_available:
        display = list(unique.values())
        try:
            actual_start, actual_end, coverage_note = _covered_range_multi(
                slot, display, lists, fallback_days, optional=optional_keys
            )
        except PartitionNotReady as error:
            raise PartitionNotReady(str(error)) from None
        # 时间槽被替换过 / 成本提醒仍要跟着数走（和单表那条路同一个 `_say`）。
        pieces = [slot.note, _cost_hint(actual_start, actual_end), coverage_note]
        return actual_start, actual_end, "；".join(part for part in pieces if part)

    # 数据源没有元数据能力：退回逐点探测。**必须逐日核对整段**——只探起点/末端
    # 会把中间缺天静默当成完整区间：合计偏小，而 SQL、图表和分区字面量看起来
    # 全都正常。这是本项目定义的头号失败形态，宁可多花 N 次点查。
    display = list(unique.values())
    required = [table for table in display if _table_key(table) not in optional_keys]
    optional_display = [table for table in display if _table_key(table) in optional_keys]
    if not required:
        raise PartitionNotReady(
            "这张多表指标的所有分量表都声明了 missing: zero——"
            "至少要有一张表负责判断数据是否已产出，否则整段没有产出也会被当成 0"
        )
    start, end, note = resolve_partition_or_raise(
        slot,
        required[0],
        checker,
        partition_key=partition_key,
        fallback_days=fallback_days,
        # **主表这一处也要传**：下面几张表都传了，只有它漏着——而它自己还带
        # 最多 2 次重试往返（`OdpsDataSource.partition_exists`）。用户关掉页面之后，
        # 这一串网络往返照样跑完，按"人走了就别再花钱"的约定说不过去。
        is_cancelled=is_cancelled,
    )
    # 这里拿到的是 `yyyymmdd` 分区字面量；`date.fromisoformat` 认 8 位纯数字
    # 是 Python 3.11 才开始的（项目声明支持 3.10），必须用 `_partition_day`。
    start_day = _partition_day(start)
    end_day = _partition_day(end)

    present_by_table: dict[str, set[str]] = {}
    for table in display:
        present: set[str] = set()
        day = start_day
        while day <= end_day:
            value = format_partition(day)
            if checker.partition_exists(table, partition_key, value, is_cancelled=is_cancelled):
                present.add(value)
            day += timedelta(days=1)
        present_by_table[table] = present

    # 起点早于某张表的历史是正常的（「今年」在 fixture 上从 1 月起，而样例只有
    # 9 月），和有元数据时一样：用各表第一个有数据的日子把起点钳到最晚的那个，
    # 而不是把历史前缀当成缺天。钳制之后**每一天**都必须有数据。
    absent = [table for table in required if not present_by_table[table]]
    if absent:
        raise PartitionNotReady(
            f"{'、'.join(absent)} 在 {start} ~ {end} 区间内没有任何可用分区。"
            f"多表指标要求每张必需分量表在整段上都有数据——请确认表名，或稍后再试"
        )
    known_starts = {
        table: _partition_day(min(present_by_table[table])) for table in required
    }
    effective_start = max(start_day, *known_starts.values())
    if effective_start > start_day:
        late = [
            f"{table}（{known_starts[table].isoformat()} 起）"
            for table in required
            if known_starts[table] > start_day
        ]
        prefix_note = (
            f"请求的起点 {start_day.isoformat()} 早于部分表的历史起点"
            f"（{'、'.join(late)}），实际从 {effective_start.isoformat()} 起算"
        )
        note = "；".join(part for part in (note, prefix_note) if part)

    for table in required:
        missing = _missing_days(present_by_table[table], effective_start, end_day)
        if missing:
            shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            raise PartitionNotReady(
                f"{table} 在 {format_partition(effective_start)} ~ {end} "
                f"的有效区间内缺少分区 {shown}（共 {len(missing)} 天）。"
                f"多表指标要求每张必需分量表在整段上都有数据——中间缺天时合计会偏小，"
                f"请补数后再查，或把区间改到完整产出的那一段"
            )

    # 可缺分量：它缺的每一天，SQL 都会用 coalesce(·, 0) 兜底，注记也必须
    # 逐日说清楚（包括表的历史起点之前的天和整段都没有分区的情况）。
    for table in optional_display:
        present = present_by_table[table]
        if not present:
            optional_note = f"{table} 在统计区间内没有分区，按 0 计"
        else:
            missing = _missing_days(present, effective_start, end_day)
            if not missing:
                continue
            shown = "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            optional_note = f"{table} 在 {shown} 缺少分区（共 {len(missing)} 天），按 0 计"
        note = "；".join(part for part in (note, optional_note) if part)
    return format_partition(effective_start), end, note
