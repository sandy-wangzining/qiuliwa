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
from collections.abc import Callable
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
        # ISO 周的**年份**必须单独算，不能拿 `substr(pt,1,4)`（日历年）来拼：
        # `weekofyear` 给的是 ISO 周号，两者在跨年那一周会打架。`pt='20251229'`
        # 是个周一、属于 ISO **2026**-W01，按日历年拼出来却是 `2025-W1`——
        # 读的人以为是一年前那一周，`bucket_bounds` 也正是这么解析的
        # （于是那一期的"天数"跟着错一年）。
        day = f"to_date({key}, 'yyyymmdd')"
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
    (re.compile(r"^(近|最近|过去|前)\s*(\d+)\s*(天|日|周|星期|礼拜)$"), "last_n_days"),
    (re.compile(r"^(本周|这周|本星期|这个星期|这星期|这礼拜)$"), "this_week"),
    (re.compile(r"^(上周|上星期|上个星期|上礼拜|上个礼拜)$"), "last_week"),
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

    def partition_exists(
        self,
        table: str,
        partition_key: str,
        value: str,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool: ...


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
    """
    text = raw or ""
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
            n = max(1, int(match.group(2)))
            if match.group(3) in ("周", "星期", "礼拜"):
                n *= 7
            return TimeSlot(
                expr=raw,
                resolved=_iso(today - timedelta(days=1)),
                is_range=True,
                range_start=_iso(today - timedelta(days=n)),
                range_end=_iso(today - timedelta(days=1)),
            )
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
    digits = dict(zip("零〇一二两三四五六七八九", "001223456789", strict=True))

    def convert(match: re.Match[str]) -> str:
        number = match.group(1)
        if "十" in number:
            tens, _, units = number.partition("十")
            if len(tens) > 1 or len(units) > 1 or "十" in units:
                raise ValueError(f"没看懂中文日期数字「{number}」，请用阿拉伯数字填写日期")
            return str(int(digits[tens] if tens else "1") * 10 + int(digits[units] if units else "0"))
        return "".join(digits[char] for char in number)

    return re.sub(r"(?<![上下])([零〇一二两三四五六七八九十]+)(?=年|月|日|号|天|周|星期|礼拜)", convert, text)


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

    # ---- 顺序：先「相对时间」词，再日期端点 ----
    # `_PATTERNS` 全是 `^...$` 全串锚定，永远不会和「区间」写法冲突（区间里要么有
    # "到/~/至"，要么就是两端日期，一条相对时间词都匹配不上），所以它放在前面是安全的。
    # **反过来放会静默错数**：`_PATTERNS` 里 `近N日` 的「7日」会被 `_DATE_TOKEN` 的
    # 裸 `cn_d` 抢走，把「近7日」读成"当月 7 号"**一天**——数字偏小 1/N，而扫描量
    # 同步偏小（成本门控抓不到），SQL 合法、分区存在、图照出，界面上毫无异常。
    # 钉住它的测试：`tests/test_partition.py::test_近N日不能退化成当月某一天`。
    relative = _match_relative(raw, today)
    if relative is not None:
        return relative

    # 再抓日期端点（**任意区间都从这儿来**）：
    #   两个以上端点 → 区间（第一个当起点、最后一个当终点），"到/至/~/-"甚至没分隔符都认
    #   一个端点 → 是完整一天就是单日；是月/年就是那个周期
    endpoints = parse_range_endpoints(raw, today)
    if len(endpoints) >= 2:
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
        if end < start and _endpoint_year_is_inherited(raw, today) and endpoints[-1][0].month < start.month:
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
            # **推断就要说出来**（同 `_period_slot` 的约定）：末段没写年，是我们替它
            # 选了"次年"。不说的话，用户在正文里只能看到一串分区字面量，得自己比对
            # 日期才知道系统按什么读的——而"12月到11月"这种**起点月恰好比终点月大 1**
            # 的写法，我们读成 12 个月，和"真写反"长得一模一样，判据分不开。
            # 这句话会串进 SQL 生成的 prompt、回答正文和 `partition_note`（图表页也会渲染）。
            note = (
                f"「{raw}」的末段没写年份，按**跨到次年**读作 "
                f"{_iso(start)} ~ {_iso(end)}"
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


#: 扫多少个分区就该提醒一句（事前成本预估）。日分区表上 90 天 = 一个季度。
#: `QIULIWA_ODPS_MAX_SCAN_BYTES`（默认 50GB）是**事后**的硬门控（MC 拒掉、不计费），
#: 这条是**事前**的提醒——用户看到"要扫 180 个分区"还有机会把问题问窄一点。
_COST_WARN_PARTITIONS = 90


def _cost_hint(start: str, end: str) -> str:
    """要扫的分区多到值得提醒时给一句，否则空串。

    区间两端都是**代码算出来**的（`resolve_time` → `to_partition_literals`），所以
    "要扫几个分区"是确定性可算的——不必等接了 MC 的成本接口才知道。一条日分区表上的
    大区间，扫描量是按区间线性放大的。
    """
    try:
        days = (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days + 1
    except ValueError:  # 非 yyyyMMdd 的分区格式（少数表按月）——算不出来就别说
        return ""
    if days <= _COST_WARN_PARTITIONS:
        return ""
    return (
        f"这一问要扫 {days} 个分区（{start} ~ {end}），扫描量按区间线性放大——"
        f"能把时间问窄一点就问窄一点"
    )


def resolve_partition_or_raise(
    slot: TimeSlot,
    table: str,
    checker: PartitionChecker,
    partition_key: str = "pt",
    fallback_days: int = 1,
    *,
    # `is_cancelled` **不留默认值**：留了之后"忘了传"是静默的——调用方以为
    # 取消了会停，实际那一串网络往返照跑（用户关掉页面还在花钱）。
    # 必填之后忘传就是 TypeError，任何走到这条路径的测试都会立刻发现。
    # 确实没有取消通道的地方（脚本、一次性工具）显式传 None。
    is_cancelled: Callable[[], bool] | None,
) -> tuple[str, str, str]:
    """解析分区并检查是否已产出。返回 (起始, 结束, 给用户看的说明)。

    分区未产出时的处置顺序：
      1. 回退到更早的分区（默认回退 1 天 = T-2），并明确告知用户
      2. 回退也没数据 → 抛 PartitionNotReady，让上层如实说"数据未产出"

    **绝不返回空结果当 0**：用户看到"昨天 DAU 为 0"会以为业务出了问题，
    而实际只是分区没跑。宁可说"我查不到"。
    """
    start, end = to_partition_literals(slot, DEFAULT_PARTITION_FORMAT)

    # 时间被代码**替换**过时（问「今年」、而今年还没有已产出的分区 → 退到上一个
    # 完整周期），那句话要跟着数走：它串进 `partition_note`，而后者进回答正文和
    # 图表页的元信息。不串的话，图表标题会写"今年"而数据是去年。
    _sub = slot.note
    # 事前成本预估：区间大得离谱时先说一句（它和"时间被替换过"的说明一样，跟着数走）
    _cost = _cost_hint(start, end)

    def _say(text: str) -> str:
        parts = [part for part in (_sub, _cost, text) if part]
        return "；".join(parts)

    def _single(value: str, note: str) -> tuple[str, str, str]:
        return value, value, _say(note)

    # `and not slot.is_range`：区间问法会**塌成一天**——"本周""本月"在周一/月初
    # 的 range_start 就等于 range_end。那种情况下回退到前一天，就是拿上周日/上月末
    # 的数回答"本周/本月"，而且提示里只说"回退了一天"，用户看不出跨了区间。
    # 区间问法一律走下面那条"只从末端往回缩、不越出起点"的路。
    if start == end and not slot.is_range:
        # 单日：向后找最近一个已产出的分区
        if checker.partition_exists(table, partition_key, end, is_cancelled=is_cancelled):
            return _single(end, "")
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

    # 区间：只从**末端**往回缩，起点保持不变。
    # 不能整体塌成一天——「本月」的末端必然是今天（永远未产出），
    # 塌缩会把 25 天的统计静默变成 1 天，而提示只说"回退了一天"，用户看不出区间被压缩了。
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
    # `is_cancelled` **不留默认值**：留了之后"忘了传"是静默的——调用方以为
    # 取消了会停，实际那一串网络往返照跑（用户关掉页面还在花钱）。
    # 必填之后忘传就是 TypeError，任何走到这条路径的测试都会立刻发现。
    # 确实没有取消通道的地方（脚本、一次性工具）显式传 None。
    is_cancelled: Callable[[], bool] | None,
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
        slot,
        tables[0],
        checker,
        partition_key=partition_key,
        fallback_days=fallback_days,
        # **主表这一处也要传**：下面几张表都传了，只有它漏着——而它自己还带
        # 最多 2 次重试往返（`OdpsDataSource.partition_exists`）。用户关掉页面之后，
        # 这一串网络往返照样跑完，按"人走了就别再花钱"的约定说不过去。
        is_cancelled=is_cancelled,
    )
    # 起点只在"主表真有这个分区"时才要求其它表对齐。
    # 区间起点早于某张表的历史是正常的（「今年」在 fixture 上从 1 月起，而样例只有 9 月），
    # 那种情况不该报错——单表路径也只核对末端。**末端**必须每张表都有，
    # 因为"一边有数、一边没数"最容易发生在新数据刚产出的那一头。
    start_exists = checker.partition_exists(tables[0], partition_key, start, is_cancelled=is_cancelled)
    for table in tables[1:]:
        values = [end] if (start == end or not start_exists) else [start, end]
        for value in dict.fromkeys(values):
            if not checker.partition_exists(table, partition_key, value, is_cancelled=is_cancelled):
                raise PartitionNotReady(
                    f"{table} 的 {partition_key}={value} 分区还没有数据，"
                    f"而这个指标要在 {tables[0]} 和它之间做关联。"
                    f"两边分区对不齐时，算出来的是「一边有数、一边没数」的比率——"
                    f"看着像个正常数字，实际没有意义。请稍后再试，或指定更早的日期。"
                )
    return start, end, note
